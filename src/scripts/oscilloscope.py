#!/usr/bin/env python3
"""
oscilloscope.py — Driver SCPI e analisador de formas de onda para substituir o
Analisador Lógico quando a placa (e opcionalmente a bateria/shunt) for medida
via osciloscópio (Tektronix, Keysight, Minipa, Hantek, Rigol, Siglent).

Transportes suportados (em ordem de preferência):
  1. PyVISA (se instalado): recursos VISA padrão (USB0::...::INSTR, TCPIP0::..., ASRL...)
  2. Socket TCP SCPI nativo (stdlib): "192.168.1.50:5025" ou "TCPIP::192.168.1.50::5025::SOCKET"
  3. USB-TMC Linux nativo (stdlib): "/dev/usbtmc0"

Uso standalone:
  # Testar identificação (*IDN?)
  python3 src/scripts/oscilloscope.py --idn /dev/usbtmc0

  # Analisar CSV exportado do osciloscópio (trigger em ch1_trigger_v, shunt opcional em ch2_shunt_v)
  python3 src/scripts/oscilloscope.py --analyze-csv captura.csv --shunt-ohms 1.0 --vdd 5.0
"""
from __future__ import annotations

import argparse
import csv
import math
import os
import re
import socket
import struct
import sys
import time
from dataclasses import dataclass, field


# ---------------------------------------------------------------------------
# Dialetos SCPI por fabricante/família
# ---------------------------------------------------------------------------
DIALECTS: dict[str, dict] = {
    "generic": {
        "arm": [":TRIG:MODE EDGE", ":TRIG:EDGE:SOUR {ch}", ":TRIG:EDGE:SLOP POS", ":TRIG:EDGE:LEV {lev}", ":SING"],
        "state_cmd": ":TRIG:STAT?",
        "done_tokens": ("STOP", "TD", "DONE", "0"),
        "source_cmd": ":WAV:SOUR {ch}",
        "setup_read": [":WAV:MODE NORM", ":WAV:FORM BYTE"],
        "preamble_cmd": ":WAV:PRE?",
        "data_cmd": ":WAV:DATA?",
    },
    "tektronix": {
        "arm": ["TRIG:A:TYP EDGE", "TRIG:A:EDGE:SOU {ch}", "TRIG:A:EDGE:SLO RISE", "TRIG:A:LEV {lev}", "ACQ:STOPA SEQ", "ACQ:STATE RUN"],
        "state_cmd": "ACQ:STATE?",
        "done_tokens": ("0", "STOP"),
        "source_cmd": "DATA:SOU {ch}",
        "setup_read": ["DATA:ENC RIB", "DATA:WID 1"],
        "preamble_cmd": "WFMOUTPRE?",
        "data_cmd": "CURVE?",
    },
    "keysight": {
        "arm": [":TRIG:MODE EDGE", ":TRIG:EDGE:SOUR {ch}", ":TRIG:EDGE:SLOP POS", ":TRIG:EDGE:LEV {lev}", ":SING"],
        "state_cmd": ":OPER:COND?",
        "done_tokens": ("0", "STOP"),
        "source_cmd": ":WAV:SOUR {ch}",
        "setup_read": [":WAV:POIN:MODE NORM", ":WAV:FORM BYTE", ":WAV:UNS ON"],
        "preamble_cmd": ":WAV:PRE?",
        "data_cmd": ":WAV:DATA?",
    },
    "rigol": {
        "arm": [":TRIG:MODE EDGE", ":TRIG:EDG:SOUR {ch}", ":TRIG:EDG:SLOP POS", ":TRIG:EDG:LEV {lev}", ":SING"],
        "state_cmd": ":TRIG:STAT?",
        "done_tokens": ("STOP",),
        "source_cmd": ":WAV:SOUR {ch}",
        "setup_read": [":WAV:MODE NORM", ":WAV:FORM BYTE"],
        "preamble_cmd": ":WAV:PRE?",
        "data_cmd": ":WAV:DATA?",
    },
    "siglent": {
        "arm": [":TRIG:MODE SINGLE", ":TRIG:EDGE:SOUR {ch}", ":TRIG:EDGE:SLOP RIS", ":TRIG:EDGE:LEV {lev}"],
        "state_cmd": ":TRIG:STAT?",
        "done_tokens": ("STOP",),
        "source_cmd": ":WAV:SOUR {ch}",
        "setup_read": [":WAV:FORM BYTE"],
        "preamble_cmd": ":WAV:PRE?",
        "data_cmd": ":WAV:DATA?",
    },
}
# Minipa / Hantek SCPI seguem o conjunto IEEE-488.2 / Keysight-like genérico
DIALECTS["minipa"] = DIALECTS["generic"]
DIALECTS["hantek"] = DIALECTS["generic"]


def _normalize_channel(ch: str, dialect: str) -> str:
    """Normaliza nome de canal (ex: '1', 'CH1', 'CHAN1') para o dialeto."""
    m = re.search(r"(\d+)", str(ch))
    num = m.group(1) if m else "1"
    if dialect in ("keysight",):
        return f"CHAN{num}"
    return f"CH{num}"


# ---------------------------------------------------------------------------
# Camada de transporte SCPI (PyVISA -> TCP Socket -> /dev/usbtmc*)
# ---------------------------------------------------------------------------
class _RawSocketTransport:
    def __init__(self, host: str, port: int, timeout: float = 5.0):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)

    def write(self, cmd: str) -> None:
        self.sock.sendall((cmd.rstrip("\n") + "\n").encode("ascii"))

    def query(self, cmd: str) -> str:
        self.write(cmd)
        chunks = []
        while True:
            data = self.sock.recv(4096)
            if not data:
                break
            chunks.append(data)
            if b"\n" in data:
                break
        return b"".join(chunks).decode("ascii", errors="replace").strip()

    def query_binary_bytes(self, cmd: str) -> bytes:
        self.write(cmd)
        buf = bytearray()
        while True:
            chunk = self.sock.recv(65536)
            if not chunk:
                break
            buf.extend(chunk)
            if buf.startswith(b"#") and len(buf) >= 2:
                ndigits = int(chr(buf[1]))
                if len(buf) >= 2 + ndigits:
                    nbytes = int(buf[2 : 2 + ndigits].decode("ascii"))
                    if len(buf) >= 2 + ndigits + nbytes:
                        return bytes(buf[2 + ndigits : 2 + ndigits + nbytes])
            elif b"\n" in chunk:
                return bytes(buf)
        return bytes(buf)

    def close(self) -> None:
        self.sock.close()


class _UsbtmcTransport:
    def __init__(self, dev_path: str):
        self.fd = os.open(dev_path, os.O_RDWR)

    def write(self, cmd: str) -> None:
        os.write(self.fd, (cmd.rstrip("\n") + "\n").encode("ascii"))

    def query(self, cmd: str) -> str:
        self.write(cmd)
        return os.read(self.fd, 65536).decode("ascii", errors="replace").strip()

    def query_binary_bytes(self, cmd: str) -> bytes:
        self.write(cmd)
        buf = bytearray(os.read(self.fd, 1024 * 1024))
        if buf.startswith(b"#") and len(buf) >= 2:
            ndigits = int(chr(buf[1]))
            nbytes = int(buf[2 : 2 + ndigits].decode("ascii"))
            while len(buf) < 2 + ndigits + nbytes:
                buf.extend(os.read(self.fd, 1024 * 1024))
            return bytes(buf[2 + ndigits : 2 + ndigits + nbytes])
        return bytes(buf)

    def close(self) -> None:
        os.close(self.fd)


class _PyVisaTransport:
    def __init__(self, resource: str, timeout_ms: int = 5000):
        import pyvisa  # type: ignore

        self.rm = pyvisa.ResourceManager()
        self.inst = self.rm.open_resource(resource)
        self.inst.timeout = timeout_ms

    def write(self, cmd: str) -> None:
        self.inst.write(cmd)

    def query(self, cmd: str) -> str:
        return str(self.inst.query(cmd)).strip()

    def query_binary_bytes(self, cmd: str) -> bytes:
        self.inst.write(cmd)
        raw = self.inst.read_raw()
        if raw.startswith(b"#") and len(raw) >= 2:
            ndigits = int(chr(raw[1]))
            nbytes = int(raw[2 : 2 + ndigits].decode("ascii"))
            return raw[2 + ndigits : 2 + ndigits + nbytes]
        return raw

    def close(self) -> None:
        self.inst.close()
        self.rm.close()


def _open_transport(resource: str, timeout: float = 5.0):
    """Abre conexão SCPI usando PyVISA (se disponível) ou socket/usbtmc nativo."""
    # 1. Dispositivo USB-TMC direto no Linux
    if resource.startswith("/dev/usbtmc"):
        return _UsbtmcTransport(resource)

    # 2. Endereço TCP direto host:port (ou TCPIP::host::port::SOCKET)
    tcp_match = re.match(r"^(?:TCPIP\d*::)?([^:]+):(?::)?(\d+)(?:::SOCKET)?$", resource, re.IGNORECASE)
    if tcp_match and not resource.upper().startswith("USB"):
        host, port = tcp_match.group(1), int(tcp_match.group(2))
        try:
            import pyvisa  # noqa: F401
            if resource.upper().startswith("TCPIP"):
                return _PyVisaTransport(resource, int(timeout * 1000))
        except ImportError:
            pass
        return _RawSocketTransport(host, port, timeout=timeout)

    # 3. PyVISA padrão
    try:
        return _PyVisaTransport(resource, int(timeout * 1000))
    except ImportError as exc:
        raise RuntimeError(
            "PyVISA não está instalado para abrir recurso VISA "
            f"'{resource}'. Instale 'pyvisa pyvisa-py' ou passe '/dev/usbtmc0' ou 'IP:5025'."
        ) from exc


# ---------------------------------------------------------------------------
# Driver principal do Osciloscópio
# ---------------------------------------------------------------------------
@dataclass
class ScopeConfig:
    resource: str
    dialect: str = "generic"
    trigger_ch: str = "CH1"
    shunt_ch: str | None = None
    vbat_ch: str | None = None
    trigger_level_v: float = 1.5
    shunt_ohms: float = 1.0
    vdd_nominal_v: float = 5.0
    timeout_s: float = 15.0

    def active_channels(self) -> list[tuple[str, str]]:
        """Retorna lista de (papel, canal) configurados."""
        chs = [("trigger", self.trigger_ch)]
        if self.shunt_ch:
            chs.append(("shunt", self.shunt_ch))
        if self.vbat_ch:
            chs.append(("vbat", self.vbat_ch))
        return chs


class ScpiOscilloscope:
    def __init__(self, cfg: ScopeConfig):
        self.cfg = cfg
        if cfg.dialect not in DIALECTS:
            raise ValueError(f"Dialeto '{cfg.dialect}' desconhecido. Use: {sorted(DIALECTS)}")
        self.dialect = DIALECTS[cfg.dialect]
        self.tx = _open_transport(cfg.resource, timeout=cfg.timeout_s)

    def identify(self) -> str:
        return self.tx.query("*IDN?")

    def arm_single(self) -> None:
        trig_ch = _normalize_channel(self.cfg.trigger_ch, self.cfg.dialect)
        for tmpl in self.dialect["arm"]:
            cmd = tmpl.format(ch=trig_ch, lev=self.cfg.trigger_level_v)
            self.tx.write(cmd)

    def wait_triggered(self, timeout_s: float | None = None) -> bool:
        deadline = time.monotonic() + (timeout_s or self.cfg.timeout_s)
        done_tokens = self.dialect["done_tokens"]
        while time.monotonic() < deadline:
            stat = self.tx.query(self.dialect["state_cmd"]).upper()
            if any(tok in stat for tok in done_tokens):
                return True
            time.sleep(0.02)
        return False

    def _parse_preamble(self, raw_pre: str) -> tuple[float, float, float, float, float]:
        """Extrai (xincr, xzero, ymult, yzero, yoff) do preâmbulo SCPI."""
        parts = [p.strip() for p in raw_pre.split(",")]
        # Formato padrão IEEE/Rigol/Keysight/Siglent:
        # format,type,points,count,xinc,xorig,xref,yinc,yorig,yref
        if len(parts) >= 10:
            try:
                xincr = float(parts[4])
                xzero = float(parts[5])
                ymult = float(parts[7])
                yzero = float(parts[8])
                yoff = float(parts[9])
                return xincr, xzero, ymult, yzero, yoff
            except ValueError:
                pass
        # Fallback seguro caso preâmbulo textual (Tektronix verbose) contenha números
        nums = [float(x) for x in re.findall(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", raw_pre)]
        if len(nums) >= 10:
            return nums[4], nums[5], nums[7], nums[8], nums[9]
        raise ValueError(f"Não foi possível interpretar preâmbulo SCPI: {raw_pre!r}")

    def fetch_channel(self, channel: str) -> tuple[list[float], list[float]]:
        ch_norm = _normalize_channel(channel, self.cfg.dialect)
        self.tx.write(self.dialect["source_cmd"].format(ch=ch_norm))
        for cmd in self.dialect["setup_read"]:
            self.tx.write(cmd)
        pre = self.tx.query(self.dialect["preamble_cmd"])
        xincr, xzero, ymult, yzero, yoff = self._parse_preamble(pre)
        raw = self.tx.query_binary_bytes(self.dialect["data_cmd"])

        # Se veio ASCII separado por vírgula em vez de binário
        if raw and not raw[:1].isdigit() and b"," in raw:
            samples = [float(v) for v in raw.decode("ascii", errors="ignore").split(",") if v.strip()]
            times = [xzero + i * xincr for i in range(len(samples))]
            return times, samples

        is_signed = self.cfg.dialect == "tektronix"
        fmt = f"{len(raw)}b" if is_signed else f"{len(raw)}B"
        counts = struct.unpack(fmt, raw)
        times = [xzero + i * xincr for i in range(len(counts))]
        volts = [(c - yoff) * ymult + yzero for c in counts]
        return times, volts

    def capture_step(self, csv_path: str | None = None) -> dict:
        """Lê os canais ativos após o trigger, salva CSV opcional e calcula métricas."""
        waveforms: dict[str, list[float]] = {}
        times_ref: list[float] = []
        for role, ch in self.cfg.active_channels():
            t, v = self.fetch_channel(ch)
            if not times_ref:
                times_ref = t
            waveforms[role] = v

        if csv_path:
            save_scope_csv(csv_path, times_ref, waveforms)

        return analyze_waveforms(
            times_ref,
            trigger_v=waveforms["trigger"],
            shunt_v=waveforms.get("shunt"),
            vbat_v=waveforms.get("vbat"),
            trigger_level_v=self.cfg.trigger_level_v,
            shunt_ohms=self.cfg.shunt_ohms,
            vdd_nominal_v=self.cfg.vdd_nominal_v,
        )

    def close(self) -> None:
        self.tx.close()


# ---------------------------------------------------------------------------
# Persistência e análise de formas de onda (online e CSV offline)
# ---------------------------------------------------------------------------
def save_scope_csv(csv_path: str, times_s: list[float], waveforms: dict[str, list[float]]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(csv_path)), exist_ok=True)
    roles = list(waveforms.keys())
    with open(csv_path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["time_s"] + [f"{r}_v" for r in roles])
        for i, t in enumerate(times_s):
            row = [f"{t:.9e}"] + [
                f"{waveforms[r][i]:.6e}" if i < len(waveforms[r]) else ""
                for r in roles
            ]
            w.writerow(row)


def analyze_waveforms(
    times_s: list[float],
    trigger_v: list[float],
    shunt_v: list[float] | None = None,
    vbat_v: list[float] | None = None,
    trigger_level_v: float = 1.5,
    shunt_ohms: float = 1.0,
    vdd_nominal_v: float = 5.0,
) -> dict:
    """Calcula latência do pulso GPIO e (quando medidos) corrente, tensão da bateria e energia."""
    if len(times_s) < 2 or len(trigger_v) < 2:
        return {"t_scope_ms": None}

    above = [v >= trigger_level_v for v in trigger_v]
    rise_idx = next((i for i in range(1, len(above)) if not above[i - 1] and above[i]), None)
    if rise_idx is None and above[0]:
        rise_idx = 0
    if rise_idx is None:
        return {"t_scope_ms": None}

    fall_idx = next((i for i in range(rise_idx + 1, len(above)) if above[i - 1] and not above[i]), None)
    if fall_idx is None:
        fall_idx = len(above) - 1

    width_s = max(0.0, times_s[fall_idx] - times_s[rise_idx])
    out: dict = {"t_scope_ms": round(width_s * 1000.0, 4)}
    end_sample = fall_idx if (not above[fall_idx] and fall_idx > rise_idx) else fall_idx + 1

    if shunt_v is not None and len(shunt_v) >= end_sample and shunt_ohms > 0:
        currents_a = [v / shunt_ohms for v in shunt_v[rise_idx:end_sample]]
        i_mean_ma = (sum(currents_a) / len(currents_a)) * 1000.0
        i_peak_ma = max(currents_a) * 1000.0

        energy_j = 0.0
        for idx in range(rise_idx, fall_idx):
            dt = max(0.0, times_s[idx + 1] - times_s[idx])
            i_a = 0.5 * (shunt_v[idx] + shunt_v[idx + 1]) / shunt_ohms
            v_sup = (
                0.5 * (vbat_v[idx] + vbat_v[idx + 1])
                if (vbat_v is not None and len(vbat_v) > idx + 1)
                else vdd_nominal_v
            )
            energy_j += v_sup * i_a * dt

        out["current_ma"] = round(i_mean_ma, 3)
        out["current_peak_ma"] = round(i_peak_ma, 3)
        out["energy_uj"] = round(energy_j * 1e6, 2)

    if vbat_v is not None and len(vbat_v) >= end_sample:
        win_v = vbat_v[rise_idx:end_sample]
        out["vbat_v"] = round(sum(win_v) / len(win_v), 4)
        out["vbat_min_v"] = round(min(win_v), 4)

    return out


def analyze_oscilloscope_csv(
    csv_path: str,
    trigger_col: str = "trigger_v",
    shunt_col: str | None = "shunt_v",
    vbat_col: str | None = "vbat_v",
    trigger_level_v: float = 1.5,
    shunt_ohms: float = 1.0,
    vdd_nominal_v: float = 5.0,
) -> dict:
    """Importa e analisa um CSV exportado pelo osciloscópio (ou salvo por save_scope_csv)."""
    times_s: list[float] = []
    trig_v: list[float] = []
    shunt_v: list[float] = []
    vbat_v: list[float] = []

    with open(csv_path, "r", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            raise ValueError(f"CSV vazio: {csv_path}")
        cols = reader.fieldnames
        t_col = "time_s" if "time_s" in cols else cols[0]
        if trigger_col not in cols:
            trigger_col = cols[1] if len(cols) > 1 else cols[0]
        has_shunt = bool(shunt_col and shunt_col in cols)
        has_vbat = bool(vbat_col and vbat_col in cols)

        for row in reader:
            times_s.append(float(row[t_col]))
            trig_v.append(float(row[trigger_col]))
            if has_shunt and row[shunt_col] != "":
                shunt_v.append(float(row[shunt_col]))
            if has_vbat and row[vbat_col] != "":
                vbat_v.append(float(row[vbat_col]))

    return analyze_waveforms(
        times_s,
        trigger_v=trig_v,
        shunt_v=shunt_v if shunt_v else None,
        vbat_v=vbat_v if vbat_v else None,
        trigger_level_v=trigger_level_v,
        shunt_ohms=shunt_ohms,
        vdd_nominal_v=vdd_nominal_v,
    )


def main() -> int:
    ap = argparse.ArgumentParser(description="Teste SCPI e analisador CSV para osciloscópio")
    ap.add_argument("--idn", help="Recurso SCPI para consultar *IDN? (ex: /dev/usbtmc0, 192.168.1.50:5025, USB0::...)")
    ap.add_argument("--analyze-csv", help="Caminho de CSV para calcular latência/corrente/energia")
    ap.add_argument("--shunt-ohms", type=float, default=1.0)
    ap.add_argument("--vdd", type=float, default=5.0)
    ap.add_argument("--trigger-level", type=float, default=1.5)
    args = ap.parse_args()

    if args.idn:
        scope = ScpiOscilloscope(ScopeConfig(resource=args.idn))
        try:
            print(scope.identify())
        finally:
            scope.close()
        return 0

    if args.analyze_csv:
        res = analyze_oscilloscope_csv(
            args.analyze_csv,
            trigger_level_v=args.trigger_level,
            shunt_ohms=args.shunt_ohms,
            vdd_nominal_v=args.vdd,
        )
        print(res)
        return 0

    ap.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
