# Codex price data

[Refresh Codex pricing](workflows/pricing.yml) runs on the default branch at 03:17 UTC daily, on changes to the updater and on manual dispatch. The first run creates the `codex-pricing` branch. Publishing requires Actions write access to that branch. The branch contains only `pricing.json`. Identical rates cause no commit.

The updater reads the [OpenAI pricing table](https://developers.openai.com/api/docs/pricing.md) and selects Standard text prices in USD per million tokens. A schema change, model removal, changed threshold, newly missing or available rate, or price change beyond a factor of two stops publication for review. Check the source and the job log before updating the parser or reviewing a large price change. Clients continue to use their last good data.

To update the offline fallback in a release PR, run `python3 -I scripts/update_pricing.py src/specular/adapters/utils/pricing.json` and review the diff. Use `--source-file PATH` to test a saved copy of the official Markdown. See [Codex usage](../docs/agents/codex.md#resource-monitoring) for cache behavior.
