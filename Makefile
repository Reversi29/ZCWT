.PHONY: check test spdx

check: spdx test

spdx:
	python3 scripts/check_spdx.py

test:
	pytest
