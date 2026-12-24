PORT ?=19697
ADDONS ?= $(HOME)/Library/Application Support/Anki2/addons21

CLOUDFLARED ?= cloudflared
# name of a Cloudflare tunnel with a fixed hostname; empty for a temporary URL
TUNNEL ?=rusuban-dev

.PHONY: run dev test new_token install_addon

run:
	uv run --project server rusuban $(if $(PORT),--port $(PORT))

# the server plus a public tunnel to it; Ctrl-C stops both
dev:
	@command -v $(CLOUDFLARED) >/dev/null || { echo "Install cloudflared first: brew install cloudflared"; exit 1; }
	@$(CLOUDFLARED) tunnel --url http://localhost:$(PORT) --loglevel warn --http-host-header localhost $(if $(TUNNEL),run $(TUNNEL)) & \
	tunnel=$$!; trap 'kill $$tunnel 2>/dev/null' EXIT; \
	uv run --project server rusuban --port $(PORT)

test:
	cd server && uv run pytest

new_token:
	@uv run --project server rusuban new-token

# a link, so the add-on follows this checkout
install_addon:
	@if [ -e "$(ADDONS)/rusuban" ] && [ ! -L "$(ADDONS)/rusuban" ]; then \
		echo "$(ADDONS)/rusuban exists and isn't a link; move it away first"; exit 1; \
	fi
	ln -sfn "$(CURDIR)/addon" "$(ADDONS)/rusuban"
	@echo "Restart Anki to load the add-on."
