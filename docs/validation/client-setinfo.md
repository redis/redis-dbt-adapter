# Redis client identity validation

The dbt Core connection manager opened an authenticated connection and ran
`SELECT 1` against Redis Open Source 8.8.4. The latest stable release at
validation, Redis ADBC v0.0.38 (`760d45293660ae0022eb400d08c87057ee900fee`),
rejected the optional integration setting and successfully connected on retry.

With driver source commit `5ad9d8a755635a0ab2084ca59d4fd07a3656238e`,
stamped `v0.0.38-5ad9d8a75` for the supplemental build, Redis `CLIENT LIST`
showed these identities while the corresponding dbt connections were open.

| `lib-name` | `lib-ver` |
| --- | --- |
| `adbc-redis(go-redis,live,dbt)` | `v0.0.38-5ad9d8a75` |
| `adbc-redis(go-redis,managed,dbt)` | `v0.0.38-5ad9d8a75` |

The same source commit passed the driver handshake tests for standalone and
cluster go-redis sockets and direct, retained, and execution Arrow sockets.
The live Redis probe used go-redis. The dbt v2 and Flight SQL identity settings
were documented and await live verification.
