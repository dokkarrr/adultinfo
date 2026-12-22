name: Scrape Vixen Group

on:
  schedule:
    - cron: "30 3 * * *"   # daily, 03:30 UTC
  workflow_dispatch:
    inputs:
      site:
        description: "Which Vixen Media Group site"
        type: choice
        options: [all, vixen, blacked, blackedraw, tushy, tushyraw, deeper, slayed, milfy, wifey]
        default: all
      start_page:
        description: 'First page: a number or "last" (blank = 1)'
        type: string
      end_page:
        description: 'Last page: a number or "last" (blank = last)'
        type: string
      full:
        description: "Read every missing page (1..last)"
        type: boolean
        default: false
      force:
        description: "Re-scrape pages even if already saved"
        type: boolean
        default: false

permissions:
  contents: write

concurrency:
  group: scrape-vixen

jobs:
  scrape:
    runs-on: ubuntu-latest
    timeout-minutes: 50
    steps:
      - uses: actions/checkout@v5
        with:
          ref: ${{ github.ref_name }}

      - uses: actions/setup-python@v6
        with:
          python-version: "3.12"
          cache: pip

      - run: pip install -r requirements.txt curl_cffi

      - name: Scrape Vixen Media Group
        env:
          SITE: ${{ inputs.site || 'all' }}
          START_PAGE: ${{ inputs.start_page }}
          END_PAGE: ${{ inputs.end_page }}
          FULL: ${{ inputs.full && '--full' || '' }}
          FORCE: ${{ inputs.force && '--force' || '' }}
        run: python vixen.py --site "$SITE" --start-page "$START_PAGE" --end-page "$END_PAGE" $FULL $FORCE

      - name: Commit Vixen JSON files
        if: always()
        run: |
          git config user.name "github-actions[bot]"
          git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
          for f in vixen.json blacked.json blackedraw.json tushy.json tushyraw.json deeper.json slayed.json milfy.json wifey.json; do
            [ -f "$f" ] && git add "$f"
          done
          git diff --cached --quiet && exit 0
          git commit -m "Update Vixen group JSON files"
          git pull --rebase
          git push
