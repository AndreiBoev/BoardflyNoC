BOOKSIM_DIR := booksim2/src
BOOKSIM     := $(BOOKSIM_DIR)/booksim
PYTHON      ?= python3

.PHONY: all booksim run sweep clean

all: run

booksim: $(BOOKSIM)

$(BOOKSIM):
	$(MAKE) -C $(BOOKSIM_DIR)

run: booksim
	$(PYTHON) scripts/boardfly.py

sweep: booksim
	$(PYTHON) scripts/boardfly.py sweep

clean:
	$(MAKE) -C $(BOOKSIM_DIR) clean
	rm -rf experiments
