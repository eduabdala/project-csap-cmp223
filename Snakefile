# =============================================================================
# Snakefile — Pipeline Reprodutível do Repositório Principal (CMP223)
# =============================================================================
# Como usar (a partir da raiz do repositório):
#   snakemake -j1              # Roda TUDO sem a placa: compila os 12 firmwares + design + catálogo + notebook + slides + delivery.tgz
#   snakemake -j1 package      # Gera apenas o pacote compactado delivery.tgz limpo
#   snakemake -j1 experiment   # Roda o EXPERIMENTO COMPLETO na bancada (MCU + LA) + atualiza tudo + gera delivery.tgz
#   snakemake -j1 clean        # Limpa todos os artefatos gerados (firmwares, CSVs, figuras, tabelas, slides, outputs do .ipynb e .tgz)
#   snakemake -n               # Dry-run: exibe o grafo de tarefas pendentes sem executar
# =============================================================================

import glob
import json
import os
import pathlib
import shutil
import tarfile

configfile: "src/analysis/config.yaml"

# Caminhos relativos à raiz do projeto
PYTHON = ".venv/bin/python" if os.path.exists(".venv/bin/python") else ("delivery/.venv/bin/python" if os.path.exists("delivery/.venv/bin/python") else "python3")
ENV_PREFIX = (
    'LD_LIBRARY_PATH=".venv/lib:${LD_LIBRARY_PATH:-}"'
    if os.path.exists(".venv/lib")
    else ('LD_LIBRARY_PATH="delivery/.venv/lib:${LD_LIBRARY_PATH:-}"' if os.path.exists("delivery/.venv/lib") else "")
)

RAW_TELEMETRY = sorted(glob.glob("data/experiments/exp_*/raw/telemetry_*.json"))

ALGS = ["kyber512", "ctru-light", "ecdh"]
VARS = ["asm", "ref"]
OPTS = ["O3", "Os"]

FIRMWARE_HEX = [
    f"src/firmware/atmega4809/build/firmware-{alg}-{var}-20MHz-{opt}.hex"
    for alg in ALGS
    for var in VARS
    for opt in OPTS
]

PREPARE_CSVS = [
    "results/processed/bench_history_tidy.csv",
    "results/processed/campaigns_history.csv",
    "results/processed/bench_tidy.csv",
    "results/processed/la_vs_uart_overhead.csv",
    "results/processed/flash_sizes.csv",
]

ANALYSIS_CSVS = [
    "results/processed/summary_bench.csv",
    "results/processed/anova_latency.csv",
    "results/processed/emmeans_ref_vs_asm.csv",
    "results/processed/cmp_ref_vs_asm.csv",
    "results/processed/cmp_Os_vs_O3.csv",
    "results/processed/cmp_kyber_vs_ctru.csv",
    "results/processed/cmp_ecdh_vs_kyber.csv",
    "results/processed/cmp_ecdh_vs_ctru.csv",
]

PROCESSED_CSVS = PREPARE_CSVS + ANALYSIS_CSVS

LATEX_TABLES = [
    "results/tables/results.tex",
    "results/tables/anova.tex",
]

FIGURE_NAMES = [
    "historico_todos_experimentos",
    "oscillogram",
    "drift_kyber_asm",
    "flash",
    "latency",
    "histogram_latency",
    "bimodality",
    "residuals",
    "tradeoff",
]

FIGURES = [
    f"results/figures/{name}.{ext}"
    for name in FIGURE_NAMES
    for ext in ["tex", "pdf", "png"]
]

SLIDE_FIGURES = [
    "slides/figures/historico_todos_experimentos.png",
    "slides/figures/slide_oscillogram.png",
    "slides/figures/slide_bancada_setup.png",
    "slides/figures/slide_flash.png",
    "slides/figures/slide_histogram_latency.png",
    "slides/figures/slide_bimodality.png",
    "slides/figures/slide_tradeoff.png",
]

SLIDE_DECKS = [
    "results/slides/01-proposta.pdf",
    "results/slides/02-parcial.pdf",
    "results/slides/01-proposta.html",
    "results/slides/02-parcial.html",
]


def _compact_la_csv_bytes(raw_bytes: bytes, is_kyber_osc: bool) -> bytes:
    """Compacta em memória linhas repetidas de nível constante dos CSVs do LA apenas para o .tgz (<16 MB)."""
    lines = raw_bytes.decode("utf-8", errors="replace").splitlines(keepends=True)
    if len(lines) < 5000:
        return raw_bytes
    out, data_rows = [], []
    for line in lines:
        if line.startswith("#") or line.startswith("sample_idx"):
            out.append(line)
        else:
            parts = line.split(",")
            if len(parts) >= 3:
                data_rows.append((float(parts[1]), parts[2], line))
    n = len(data_rows)
    for i, (t_s, d0, line) in enumerate(data_rows):
        keep = (i == 0 or i == n - 1 or (is_kyber_osc and t_s <= 2.0))
        if not keep and (data_rows[i - 1][1] != d0 or (i + 1 < n and data_rows[i + 1][1] != d0)):
            keep = True
        if keep:
            out.append(line)
    return "".join(out).encode("utf-8")


def build_delivery_tgz(out_tgz="delivery.tgz"):
    """Empacota a pasta delivery/ em delivery.tgz (<16 MB) sem alterar os arquivos brutos em disco."""
    import io
    exclude_dirs = {".venv", "node_modules", ".snakemake", "__pycache__", ".ipynb_checkpoints", "build", ".quarto", "analise_files", ".cache"}
    exclude_files = {".env", "delivery.tgz", "parcial.tgz", "analise.html"}

    with tarfile.open(out_tgz, "w:gz") as tar:
        for root, dirs, files in os.walk("delivery"):
            dirs[:] = sorted(d for d in dirs if d not in exclude_dirs)
            rel_root = pathlib.Path(root)
            tar.add(root, arcname=str(rel_root), recursive=False)
            for fname in sorted(files):
                if fname in exclude_files or fname.endswith(".pyc"):
                    continue
                fpath = rel_root / fname
                parts = fpath.parts
                if len(parts) >= 3 and parts[0] == "delivery" and parts[1] == "results" and fname != ".gitkeep":
                    continue
                if len(parts) == 4 and parts[:3] == ("delivery", "slides", "figures") and fname.endswith(".png"):
                    continue
                if fname.startswith("la_") and fname.endswith(".csv"):
                    data = _compact_la_csv_bytes(fpath.read_bytes(), fname in ("la_kyber512_asm_O3_20MHz.csv", "la_kyber512_asm_O3_20MHz_b01.csv"))
                    ti = tar.gettarinfo(str(fpath), arcname=str(fpath))
                    ti.size = len(data)
                    tar.addfile(ti, io.BytesIO(data))
                else:
                    tar.add(str(fpath), arcname=str(fpath), recursive=False)
    shutil.copy2(out_tgz, "parcial.tgz")
    size_mb = os.path.getsize(out_tgz) / (1024 * 1024)
    print(f"[PACKAGE] Gerados {out_tgz} e parcial.tgz ({size_mb:.2f} MB) — arquivos em disco preservados integralmente.")


# ---- Meta padrão (sem placa): compila os 12 firmwares + design + catálogo + notebook + slides + delivery.tgz ----
rule all:
    input:
        FIRMWARE_HEX,
        "results/processed/design.csv",
        "data/experiments/catalog.csv",
        PROCESSED_CSVS,
        LATEX_TABLES,
        FIGURES,
        SLIDE_FIGURES,
        SLIDE_DECKS,
        "delivery.tgz"

# ---- 0. Compilação bare-metal dos 12 firmwares AVR (ATmega4809 @ 20 MHz) ----
rule build_firmware:
    output:
        hex="src/firmware/atmega4809/build/firmware-{alg}-{var}-20MHz-{opt}.hex"
    shell:
        r"""
        rm -f src/firmware/atmega4809/build/*.o src/firmware/atmega4809/build/*.elf
        make -C src/firmware/atmega4809 ALG={wildcards.alg} VARIANT={wildcards.var} OPT=-{wildcards.opt} F_CPU=20000000UL
        cp src/firmware/atmega4809/build/firmware-{wildcards.alg}-{wildcards.var}.hex {output.hex}
        """

rule firmware:
    input:
        FIRMWARE_HEX

# ---- 1. Matriz de planejamento experimental fatorial (pyDOE3) ----
rule design:
    input:
        "src/analysis/config.yaml"
    output:
        "results/processed/design.csv"
    shell:
        "{ENV_PREFIX} {PYTHON} src/analysis/design.py --config {input} --out {output}"

# ---- 2. Auditoria dos dados brutos e geração do catálogo de campanhas ----
rule catalog:
    input:
        RAW_TELEMETRY
    output:
        "data/experiments/catalog.csv"
    shell:
        "{ENV_PREFIX} {PYTHON} src/analysis/catalog.py"

# ---- 3a. Ingestão dos dados brutos (prepare.py -> results/processed/) ----
rule prepare:
    input:
        catalog="data/experiments/catalog.csv",
        script="src/analysis/prepare.py"
    output:
        PREPARE_CSVS
    shell:
        "{ENV_PREFIX} {PYTHON} {input.script}"

# ---- 3b. Execução completa do caderno analise.qmd em R/Quarto (estatística, tabelas e figuras TikZ/PDF/PNG) ----
rule analysis_notebook:
    input:
        csvs=PREPARE_CSVS,
        qmd="src/analysis/analise.qmd",
        tema="src/analysis/R/tema.R",
        photo="slides/figures/bancada.jpg"
    output:
        ANALYSIS_CSVS,
        LATEX_TABLES,
        FIGURES,
        SLIDE_FIGURES,
        "src/analysis/analise.html"
    shell:
        "quarto render {input.qmd}"

# ---- 4. Renderização das apresentações Marp (PDF e HTML) ----
rule slides:
    input:
        md1="slides/01-proposta.md",
        md2="slides/02-parcial.md",
        figs=SLIDE_FIGURES
    output:
        SLIDE_DECKS
    shell:
        r"""
        if [ ! -d "node_modules" ]; then npm ci --no-audit --no-fund; fi
        npm run pdf
        npm run html
        """

# ---- 5. Empacotamento do entregável delivery.tgz ----
rule package:
    input:
        "delivery/README.md",
        "delivery/Snakefile",
        "delivery/Makefile",
        "delivery/flake.nix",
        "delivery/data/experiments/catalog.csv",
        "delivery/src/analysis/prepare.py",
        "delivery/src/analysis/analise.qmd",
        "delivery/src/analysis/R/tema.R"
    output:
        "delivery.tgz"
    run:
        build_delivery_tgz(output[0])

# ---- 6. Experimento completo de ponta a ponta (Bancada + Catálogo + Notebook + Slides + delivery.tgz) ----
def _instrument_flags(cfg):
    if str(cfg.get("use_scope", "false")).lower() in ("1", "true", "yes"):
        parts = [
            "--use-scope",
            f"--scope-dialect {cfg.get('scope_dialect', 'generic')}",
            f"--scope-resource {cfg.get('scope_resource', '/dev/usbtmc0')}",
            f"--scope-trigger-ch {cfg.get('scope_trigger_ch', 'CH1')}",
            f"--shunt-ohms {cfg.get('shunt_ohms', 1.0)}",
            f"--vdd {cfg.get('vdd', 5.0)}",
        ]
        if cfg.get("scope_shunt_ch"):
            parts.append(f"--scope-shunt-ch {cfg['scope_shunt_ch']}")
        if cfg.get("scope_vbat_ch"):
            parts.append(f"--scope-vbat-ch {cfg['scope_vbat_ch']}")
        return " ".join(parts)
    if str(cfg.get("use_la", "true")).lower() in ("0", "false", "no"):
        return "--no-la"
    return "--use-la"

rule experiment:
    params:
        mode=config.get("mode", "bench"),
        port=config.get("port", config.get("serial_port", "/dev/ttyACM0")),
        n=config.get("iterations", 30),
        seed=config.get("seed", 42),
        tag=config.get("tag", "bench_campanha_completa_nix"),
        blocks=config.get("blocks", 5),
        inst_flags=_instrument_flags(config)
    shell:
        r"""
        {ENV_PREFIX} {PYTHON} src/analysis/run_experiment.py \
            --mode {params.mode} --port {params.port} {params.inst_flags} \
            --alg all --variants asm ref --opts O3 Os --clocks 20 \
            -n {params.n} --seed {params.seed} --blocks {params.blocks} \
            --tag {params.tag}
        {ENV_PREFIX} {PYTHON} src/analysis/design.py --config src/analysis/config.yaml --out results/processed/design.csv
        {ENV_PREFIX} {PYTHON} src/analysis/catalog.py
        cp data/experiments/catalog.csv delivery/data/experiments/catalog.csv
        {ENV_PREFIX} {PYTHON} src/analysis/prepare.py
        quarto render src/analysis/analise.qmd
        if [ ! -d "node_modules" ]; then npm ci --no-audit --no-fund; fi
        npm run pdf
        npm run html
        snakemake -j1 --forcerun package
        """

# ---- 7. Apenas coleta física na bancada (ATmega4809 + LA ou Osciloscópio SCPI) ----
rule bench:
    params:
        port=config.get("port", config.get("serial_port", "/dev/ttyACM0")),
        n=config.get("iterations", 30),
        seed=config.get("seed", 42),
        tag=config.get("tag", "bench_campanha_completa_nix"),
        blocks=config.get("blocks", 5),
        inst_flags=_instrument_flags(config)
    shell:
        r"""
        {ENV_PREFIX} {PYTHON} src/analysis/run_experiment.py \
            --mode bench --port {params.port} {params.inst_flags} \
            --alg all --variants asm ref --opts O3 Os --clocks 20 \
            -n {params.n} --seed {params.seed} --blocks {params.blocks} \
            --tag {params.tag}
        {ENV_PREFIX} {PYTHON} src/analysis/catalog.py
        """

# ---- 7b. Campanha complementar sem otimização: -O0 vs. controles -O3 na mesma sessão ----
# As configurações que não compilam em -O0 (Flash ou asm do micro-ecc) ficam em
# raw/build_failures.csv; o -O3 delas é pulado (--drop-unpaired). Um bloco que trave
# (ex.: estouro de pilha) descarta só a sua configuração (--keep-going).
rule experiment_O0:
    params:
        port=config.get("port", config.get("serial_port", "/dev/ttyACM0")),
        n=config.get("iterations", 30),
        seed=config.get("seed", 42),
        blocks=config.get("blocks", 5)
    shell:
        r"""
        {ENV_PREFIX} {PYTHON} src/analysis/run_experiment.py \
            --mode bench --port {params.port} \
            --alg all --variants asm ref --opts O0 O3 --clocks 20 \
            -n {params.n} --seed {params.seed} --blocks {params.blocks} \
            --skip-unbuildable --drop-unpaired --keep-going \
            --tag bench_O0_vs_O3 || echo "!! campanha -O0 incompleta (veja schedule.json)"
        {ENV_PREFIX} {PYTHON} src/analysis/catalog.py
        cp data/experiments/catalog.csv delivery/data/experiments/catalog.csv
        {ENV_PREFIX} {PYTHON} src/analysis/prepare.py
        quarto render src/analysis/analise.qmd
        """

# ---- 8. Limpeza de todos os artefatos derivados para testar ou commitar do zero ----
rule clean:
    run:
        for base in [pathlib.Path("."), pathlib.Path("delivery")]:
            shutil.rmtree(base / "src/firmware/atmega4809/build", ignore_errors=True)
            shutil.rmtree(base / "results/.cache", ignore_errors=True)
            shutil.rmtree(base / "src/analysis/analise_files", ignore_errors=True)
            shutil.rmtree(base / ".quarto", ignore_errors=True)
            for pattern in [
                "results/processed/*.csv",
                "results/tables/*.tex",
                "results/figures/*.tex",
                "results/figures/*.png",
                "results/figures/*.pdf",
                "results/slides/*",
                "slides/figures/*.png",
                "src/analysis/analise.html",
                "src/analysis/*.knit.md",
                "src/analysis/*.rmarkdown",
                "artigo/figures/*.tex",
                "artigo/figures/*.pdf",
                "artigo/figures/*.png",
                "artigo/tables/*.tex",
                "artigo/main.pdf",
                "artigo/*.aux",
                "artigo/*.log",
                "artigo/*.out",
                "artigo/*.toc",
                "artigo/*.fls",
                "artigo/*.fdb_latexmk",
                "artigo/*.synctex.gz",
                "artigo/*.bbl",
                "artigo/*.blg",
                "artigo/*.cut",
            ]:
                for f in glob.glob(str(base / pattern)):
                    if os.path.isfile(f):
                        os.remove(f)
            nb_path = base / "src/analysis/analise.ipynb"
            if nb_path.exists():
                nb = json.loads(nb_path.read_text(encoding="utf-8"))
                for c in nb.get("cells", []):
                    if c.get("cell_type") == "code":
                        c["outputs"] = []
                        c["execution_count"] = None
                nb_path.write_text(json.dumps(nb, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        for pkg in ["delivery.tgz", "parcial.tgz"]:
            if os.path.exists(pkg):
                os.remove(pkg)
        print("[OK] Repositório e delivery/ limpos! Todos os resultados gerados foram removidos.")
