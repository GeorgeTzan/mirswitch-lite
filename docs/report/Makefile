# Build the course report: make (needs pdflatex, bibtex and the IEEEtran class).
# `make figures` redraws the print figures (print_figures.py, needs the repo venv).

TEX     = pdflatex -interaction=nonstopmode -halt-on-error
BIBTEX  = bibtex
MAIN    = main

.PHONY: all clean figures check

all: $(MAIN).pdf

$(MAIN).pdf: $(MAIN).tex refs.bib $(wildcard figures/*.png figures/*.jpg)
	$(TEX) $(MAIN)
	$(BIBTEX) $(MAIN)
	$(TEX) $(MAIN)
	$(TEX) $(MAIN)

figures:
	cd ../.. && PYTHONPATH=. .venv/bin/python docs/report/print_figures.py

# Fails if the PDF has unresolved references or citations.
check: $(MAIN).pdf
	! pdftotext $(MAIN).pdf - | grep -n '??'
	! grep -n 'undefined' $(MAIN).log

clean:
	rm -f $(MAIN).aux $(MAIN).bbl $(MAIN).blg $(MAIN).log $(MAIN).out $(MAIN).toc
