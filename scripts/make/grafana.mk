# =============================================================================
# GRAFANA ALERTING SETUP
# =============================================================================
# All API calls go through 'docker exec' inside the Grafana container,
# bypassing Traefik, DNS and TLS. Works in any environment.

##@ Grafana Observability

##@help grafana-setup-telegram
## Configures the Telegram alerting contact point inside Grafana via the Provisioning API.
.PHONY: grafana-setup-telegram
grafana-setup-telegram: ## Configure Grafana Alerting: Telegram contact point + notification policy
	@PROJECT_NAME=$(PROJECT_NAME) \
	 GRAFANA_ENABLED=$(GRAFANA_ENABLED) \
	 DASHBOARD_ADMIN_USER=$(DASHBOARD_ADMIN_USER) \
	 DASHBOARD_ADMIN_PASSWORD=$(DASHBOARD_ADMIN_PASSWORD) \
	 WATCHDOG_TELEGRAM_BOT_TOKEN=$(WATCHDOG_TELEGRAM_BOT_TOKEN) \
	 WATCHDOG_TELEGRAM_RECIPIENT_ID=$(WATCHDOG_TELEGRAM_RECIPIENT_ID) \
	 bash ./scripts/setup-grafana-alerting.sh

##@help grafana-test-alert
## Sends a test alert via Telegram (bot token + chat ID) and then evaluates the
## provisioned contact point template through Grafana's notification pipeline,
## catching text/template errors that the direct API call cannot see.
.PHONY: grafana-test-alert
grafana-test-alert: ## Send a test Telegram message and evaluate the contact point template
	@echo "🧪 Sending test message via Telegram Bot API..."
	@RESPONSE=$$(curl -sS \
		-H "Content-Type: application/json" \
		"https://api.telegram.org/bot$(WATCHDOG_TELEGRAM_BOT_TOKEN)/sendMessage" \
		--data-raw "{\"chat_id\": \"$(WATCHDOG_TELEGRAM_RECIPIENT_ID)\", \"parse_mode\": \"HTML\", \"disable_web_page_preview\": true, \"text\": \"🔵 <b>[Grafana]<\/b> <code>$(DOMAIN)<\/code> · <b>Test notification OK<\/b>\n• Stack: <code>$(PROJECT_NAME)<\/code> · Time: $$(date '+%Y-%m-%d %H:%M:%S %Z')\"}"); \
	if echo "$$RESPONSE" | grep -q '"ok":true'; then \
		echo "  ✅ Message sent! Check your Telegram bot."; \
	else \
		echo "  ❌ Failed. Response: $$RESPONSE"; \
		echo "  Check WATCHDOG_TELEGRAM_BOT_TOKEN and WATCHDOG_TELEGRAM_RECIPIENT_ID in .env"; \
	fi
	@echo ""
	@echo "🔧 Evaluating the provisioned contact point template via Grafana..."
	@PROJECT_NAME=$(PROJECT_NAME) \
	 GRAFANA_ENABLED=$(GRAFANA_ENABLED) \
	 DASHBOARD_ADMIN_USER=$(DASHBOARD_ADMIN_USER) \
	 DASHBOARD_ADMIN_PASSWORD=$(DASHBOARD_ADMIN_PASSWORD) \
	 WATCHDOG_TELEGRAM_BOT_TOKEN=$(WATCHDOG_TELEGRAM_BOT_TOKEN) \
	 DOMAIN=$(DOMAIN) \
	 bash ./scripts/test-grafana-template.sh
