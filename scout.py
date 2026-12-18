name: Setup Scout

on:
  schedule:
    # every 15 minutes, 2 minutes after the candle closes, Monday-Friday, 06:00-20:59 UTC
    - cron: "2,17,32,47 6-20 * * 1-5"
  workflow_dispatch:
    inputs:
      test_message:
        description: "Send a test message to Telegram (type 1)"
        default: "0"

permissions:
  contents: write

concurrency: scout

jobs:
  scan:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - name: Scan
        env:
          TWELVEDATA_KEY: ${{ secrets.TWELVEDATA_KEY }}
          TG_BOT_TOKEN: ${{ secrets.TG_BOT_TOKEN }}
          TG_CHAT_ID: ${{ secrets.TG_CHAT_ID }}
          TEST_MESSAGE: ${{ github.event.inputs.test_message }}
          # ---- settings you can change ----
          SYMBOLS: "EUR/USD"
          BROKER_TZ: "Europe/Helsinki"
          TRIG_LOOKBACK: "3"
        run: python scout.py
      - name: Save what was sent
        run: |
          git config user.name "setup-scout"
          git config user.email "setup-scout@users.noreply.github.com"
          git add state.json history.csv 2>/dev/null || true
          git diff --cached --quiet || (git commit -m "scout: signal log" && git push)
