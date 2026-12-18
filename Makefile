CMD ?= .venv/bin/gmd
UV_NO_PROXY := env -u http_proxy -u https_proxy -u all_proxy -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY uv

.PHONY: check live-smoke live-smoke-headless
check:
	$(UV_NO_PROXY) sync -q
	uv run ruff check .
	uv run -- mypy src/
	uv run -- pytest --cov=gemdelegate --cov-report=term-missing --cov-fail-under=75 tests
	@tmp=$$(mktemp -d) && \
		GEMDELEGATE_CONFIG_DIR=$$tmp ./scripts/verify-cli $(CMD) "profile list" "profile remove demo"; rc=$$?; rm -rf $$tmp; exit $$rc

live-smoke:
	uv run -- pytest -o addopts="-q -s" -m live tests/test_live_smoke.py

live-smoke-headless:
	GEMDELEGATE_LIVE_HEADLESS=1 uv run -- pytest -o addopts="-q -s" -m live tests/test_live_smoke.py -k headless
