# Row by Row: a visual SQL simulator (offline Mac app)

An interactive, step-by-step SQL course. Every lesson plays a query clause by clause: source table rows light
up as they are read, kept, dropped (or "unknown" for NULL), grouped and joined. You see the result set and the
mock shop page it feeds. A real SQLite engine ([sql.js](https://github.com/sql-js/sql.js), asm.js build,
vendored as `sql-asm.js`, MIT) computes every highlight and result, so the app runs fully offline.

- 22 lessons in 6 chapters: SELECT, WHERE, ORDER BY/LIMIT, NULL logic, CASE, DISTINCT, INNER/LEFT JOIN,
  NOT EXISTS, aggregates, GROUP BY, WHERE vs HAVING, join fan-out, subqueries, CTEs, ROW_NUMBER top-N,
  running totals, LAG, transactions, indexes + EXPLAIN QUERY PLAN, SQL injection vs parameters.
- Keyboard: ← → step · R replay · P autoplay · ⌘K search. Progress is saved locally.
- Sandbox: free SQL against your own copy of the sample bookshop database (Reset restores it).
- The sample data (a small bookshop) is fictional.

## Run it

```bash
open index.html                      # any browser, no server needed
```

## Build the Mac app

```bash
./mac/build_app.sh                   # on a Mac with Xcode CLT: native WKWebView app (ad-hoc signed)
./mac/build_app.sh --launcher        # no compiler: opens the page in a Chrome/Edge/Brave app window (else Safari)
open "dist/Row by Row.app"
```

Drag `dist/Row by Row.app` to /Applications. If macOS blocks a copy you downloaded, run
`xattr -dr com.apple.quarantine "/Applications/Row by Row.app"` once, or right-click → Open.
