# Jusoor

## OpenRouter setup

Set `OPENROUTER_API_KEY` in a local `.env` file. The profile extractor uses
OpenRouter's free-model router (`openrouter/free`) by default. To choose another
model, set `PROFILE_MODEL`; to use a custom OpenRouter-compatible endpoint, set
`OPENROUTER_BASE_URL`.