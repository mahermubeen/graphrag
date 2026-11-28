# Data structures, algorithms and performance

DSA here is vocabulary for review: spotting the loop-inside-a-loop that should be a hash map, before it reaches production. Measure before optimising, but never ship an obvious O(n²) on unbounded input.

## Review checklist (run on every diff)
- [ ] **Nested loops over collections** that can grow: can the inner lookup be a `Map`/`Set`/`dict`/index? O(n·m) → O(n+m).
- [ ] **`array.includes` / `indexOf` / `find` / `in list` inside a loop** → build a `Set`/`Map` once.
- [ ] **Repeated work inside loops:** regex compilation, JSON parse, date parsing, sorting, DB/API calls. Hoist it out.
- [ ] **Sorting** only when needed; for "top k" use a heap or partial sort. Know the sort is O(n log n).
- [ ] **String building** in loops uses join/builders, not repeated concatenation in languages where that is quadratic.
- [ ] **Recursion depth** is bounded or converted to iteration for user-controlled input.
- [ ] **Unbounded input** (request bodies, uploads, list sizes, regex input) has a size limit. Watch for catastrophic-backtracking regexes (ReDoS).
- [ ] **Memory:** streams/iterators/pagination for large files and result sets instead of loading everything.
- [ ] State the complexity in the PR when touching a hot path ("O(n) per request, n ≤ 500").

## Choosing a structure
| Need | Use |
|---|---|
| Membership / dedupe | Set / hash set |
| Lookup by key | Map / dict / object keyed by id |
| Ordered by key, range queries | Sorted array + binary search, tree map, DB index |
| FIFO work | Queue / deque (not `array.shift()` in a hot loop) |
| Priority / top-k / scheduling | Heap / priority queue |
| Graph / dependencies | Adjacency list + BFS/DFS, topological sort |
| Prefix search / autocomplete | Trie or DB prefix index |
| Counting | Counter / Map<key, number> |
| Sliding window, two pointers | When the problem is "contiguous range" on arrays/strings |

## Recognising the pattern
Most interview problems and many real hot paths are one of these. Name the pattern, then the code is easy to write and to check.

| Pattern | Recognise it when | Typical cost |
|---|---|---|
| Hash map / set | "seen before?", counting, pairs that sum to X, grouping | O(n) |
| Two pointers | Sorted array, pairs/triplets, in-place dedupe, palindromes | O(n) |
| Sliding window | Longest/shortest contiguous subarray or substring with a condition; rate limiting over time | O(n) |
| Prefix sums | Many range-sum queries, "subarray sums to k" (with a map) | O(n) build, O(1) query |
| Binary search | Sorted data, or "minimum X such that condition holds" (search on the answer) | O(log n) |
| BFS | Shortest path in unweighted graphs/grids, levels, "minimum steps" | O(V+E) |
| DFS / backtracking | All combinations/permutations, connected components, cycle detection | exponential / O(V+E) |
| Topological sort | Dependencies, build order, course schedule, DAG of tasks | O(V+E) |
| Heap / priority queue | Top-k, k-way merge, scheduling, Dijkstra, running median | O(n log k) |
| Union-find | Connectivity, grouping, merging accounts/entities | ~O(1) amortised |
| Monotonic stack / deque | Next greater element, sliding-window max, histogram areas | O(n) |
| Dynamic programming | Overlapping subproblems + optimal substructure: counts, min cost, knapsack, edit distance | O(states × transitions) |
| Trie | Prefix search, autocomplete, word games | O(length) |
| Intervals (sort + sweep) | Merging bookings, overlaps, meeting rooms | O(n log n) |

## Databases
Full rules: `DATABASE.md` (schema, constraints, migrations, transactions, RLS, indexes). Review checklist:
- [ ] **No N+1 queries:** a query inside a loop over results → join, `IN (...)`, batch loader (DataLoader), or eager loading.
- [ ] Every `WHERE`, `JOIN` and `ORDER BY` column on a large table has an index; check with `EXPLAIN` / `EXPLAIN ANALYZE`.
- [ ] Select only needed columns; no `SELECT *` in hot paths.
- [ ] Pagination: keyset (cursor) pagination for large/infinite lists, not deep `OFFSET`.
- [ ] Writes that belong together run in one transaction; long transactions are avoided.
- [ ] Counts, aggregates and search over large tables are precomputed or indexed, not computed per request.
- [ ] MongoDB: queries match an index (`explain()`), documents don't grow unbounded arrays, schema validated in code.

## System design
Full guide: `SYSTEM_DESIGN.md` (caching, rate limiting, queues, load balancing, replication, sharding, Kafka, Redis, microservices, Kubernetes, observability). Quick checks on every diff:
- [ ] New expensive read path: cache it? Key, TTL, invalidation, stampede.
- [ ] New public or costly endpoint: rate limited per user and IP, shared across instances.
- [ ] New network call: timeout, retries only if idempotent, fallback.
- [ ] New slow task: queued, idempotent, not in the request.
- [ ] Real-time (WebSockets/SSE): heartbeat, reconnection with backoff, ordering/dedup, backpressure, auth on connect.
- [ ] No in-memory state that breaks with two instances.

## Frontend performance
- [ ] Bundle: code-split routes, lazy-load heavy components, no whole-library imports for one function.
- [ ] Images: right size and format, lazy-loaded, explicit dimensions (no layout shift).
- [ ] Lists > 100 items are virtualised (FlatList / FlashList on mobile, virtual lists on web).
- [ ] Avoid re-renders: stable props, memoisation only where profiling shows it helps.
- [ ] Debounce/throttle input-driven requests; cancel stale requests; disable submit while pending. This saves cost and load but is not a security control: the server still rate-limits.
- [ ] Core Web Vitals budget (LCP < 2.5s, INP < 200ms, CLS < 0.1) checked with Lighthouse for public pages.

## How to verify
- Unit-test the algorithm with edge cases: empty, one element, duplicates, max size.
- Benchmark hot paths (`vitest bench`, `pytest-benchmark`, `go test -bench`, `cargo bench`) when changing them.
- Load-test critical endpoints (k6, autocannon, locust) before launch; record p50/p95/p99 and error rate.
