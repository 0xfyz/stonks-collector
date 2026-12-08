# Stormwind Stonks collector

Every hour, GitHub Actions downloads the current WoW Forever auction house prices from Blizzard's public API (`collector/fetch.py --region ALL`) and keeps that hour's files as a workflow artifact for 30 days.

Needs the repository secrets `BNET_CLIENT_ID` and `BNET_CLIENT_SECRET`.
