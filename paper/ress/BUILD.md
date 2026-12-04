# CL-TAV-UR — RESS manuscript source

Select `main.tex` and pdfLaTeX in Overleaf. For a local build, run from this directory:

    pdflatex -interaction=nonstopmode -halt-on-error main.tex
    bibtex main
    pdflatex -interaction=nonstopmode -halt-on-error main.tex
    pdflatex -interaction=nonstopmode -halt-on-error main.tex

Use a TeX distribution with Elsevier's `elsarticle` bundle. No simulator, network target or experimental runtime is needed to typeset the paper. The seven embedded PDFs are in `figures/`; manuscript Figure 3 is the sequence diagram, whose stable project ID is 04. Source diagrams remain editable in the repository.

## Rebuilding publication figures in the repository

For architecture, state machine and sequence diagrams, use draw.io Desktop's native exporter with the original `.drawio` file as input. Export to a staging directory first:

    draw.io --export --format pdf --crop --border 4 --output <staging>/<stem>.pdf <stem>.drawio
    draw.io --export --format svg --crop --border 4 --output <staging>/<stem>.svg <stem>.drawio

Do not use a default portrait print page or convert a preview bitmap back to PDF. Inspect the cropped page, arrows, subscripts, lane boundaries and outermost labels before replacing an asset. Model drawings describe the testbed design; for what was actually measured, consult the experiment definitions and results in the text.

The four quantitative plots use `scripts/plot_ress_figures.py` and the frozen Stage 3 JSON ledger. With the repository available, run `python scripts/check_ress_package.py` to verify data identities, the figure set, copied PDF bytes, and citation/label resolution. This is an integrity check, not an instruction to rerun experiments.
