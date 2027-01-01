.PHONY: check test spdx demo check-freecad

check: spdx test

demo:
	python3 scripts/demo_cylinder.py
	python3 scripts/demo_freecad.py
	python3 scripts/demo_typed.py
	python3 scripts/demo_platform.py
	python3 scripts/demo_merge.py
	python3 scripts/demo_sync.py
	python3 scripts/demo_web.py

spdx:
	python3 scripts/check_spdx.py

test:
	pytest

check-freecad:
	python3 scripts/check_freecad.py
