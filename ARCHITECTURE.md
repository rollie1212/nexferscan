# Architecture

Three finite Railway jobs share a PostgreSQL database. Collection uses DeepSeek Search, then Fetch, checks source and freshness, deduplicates, classifies with DeepSeek JSON mode, and persists evidence and Ukrainian summaries. Daily and weekly jobs render deterministic Ukrainian Markdown and reconcile pages in Notion. PostgreSQL advisory locks serialize executions of each job. Usage reservations persist before outbound requests.

Search metadata and corroborating publication dates in publisher markup are stored separately from AI content. Only source URLs supplied by the search provider enter the pipeline. The application uses fixed outbound API hosts with redirects disabled.
