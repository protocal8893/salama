# Benchmark on GitHub, salama 0.0.15

salama 0.0.15 (commit 966090e) against FastAPI with uvicorn and with Granian, and against salama 0.0.14 (`:old`), made by
[`bench.yml`](../.github/workflows/bench.yml) on 28 December 2026: [run 52301198431](https://github.com/protocal8893/salama/actions/runs/52301198431). Every job gets a machine of its
own, with a CPU that can be slower or faster: only compare the servers of one Python version. The server has 2 CPUs, the load
generator the others; Postgres has one.

### middleware: Python 3.14.11 free-threaded, 2 CPUs, 64 connections, 3 x 6 s

| test | server | req/s | lowest to highest | p50 ms | p99 ms | ok |
|---|---|---:|---:|---:|---:|---:|
| json | fastapi-uvicorn | 6,312 | 6,221 to 6,397 | 10.17 | 10.41 | 100.00% |
| json | salama | 18,928 | 18,831 to 18,997 | 3.14 | 8.09 | 100.00% |

### db: Python 3.14.11 free-threaded, 2 CPUs, 64 connections, 3 x 6 s

| test | server | req/s | lowest to highest | p50 ms | p99 ms | ok |
|---|---|---:|---:|---:|---:|---:|
| db-20-rows | fastapi-uvicorn | 4,958 | 4,952 to 4,977 | 13.03 | 14.81 | 100.00% |
| db-20-rows | fastapi-granian | 4,624 | 4,618 to 4,626 | 12.13 | 40.24 | 100.00% |
| db-20-rows | salama | 10,049 | 10,009 to 10,050 | 6.36 | 11.21 | 100.00% |
| db-20-rows | salama:old | 9,672 | 9,612 to 9,681 | 5.88 | 21.84 | 100.00% |
| db-single-row | fastapi-uvicorn | 5,557 | 5,528 to 5,636 | 11.45 | 12.70 | 100.00% |
| db-single-row | fastapi-granian | 5,271 | 5,248 to 5,303 | 11.46 | 25.96 | 100.00% |
| db-single-row | salama | 12,661 | 12,641 to 12,706 | 5.07 | 8.08 | 100.00% |
| db-single-row | salama:old | 12,001 | 11,760 to 12,019 | 4.98 | 19.08 | 100.00% |

### plain: Python 3.14.11 free-threaded, 2 CPUs, 64 connections, 3 x 6 s

| test | server | req/s | lowest to highest | p50 ms | p99 ms | ok |
|---|---|---:|---:|---:|---:|---:|
| body-validation | fastapi-uvicorn | 10,052 | 9,942 to 10,077 | 6.38 | 6.71 | 100.00% |
| body-validation | fastapi-granian | 9,141 | 9,066 to 9,224 | 6.99 | 10.50 | 100.00% |
| body-validation | salama | 73,467 | 73,007 to 74,549 | 0.86 | 1.47 | 100.00% |
| body-validation | salama:old | 48,310 | 47,962 to 51,967 | 0.29 | 24.28 | 100.00% |
| json | fastapi-uvicorn | 14,290 | 14,097 to 14,373 | 4.48 | 4.83 | 100.00% |
| json | fastapi-granian | 13,957 | 13,944 to 14,096 | 4.60 | 5.27 | 100.00% |
| json | salama | 174,137 | 174,067 to 174,290 | 0.36 | 0.56 | 100.00% |
| json | salama:old | 66,393 | 65,472 to 66,758 | 0.65 | 11.80 | 100.00% |
| path+query | fastapi-uvicorn | 10,550 | 10,459 to 10,705 | 6.08 | 6.44 | 100.00% |
| path+query | fastapi-granian | 10,393 | 10,001 to 10,528 | 6.18 | 7.68 | 100.00% |
| path+query | salama | 137,465 | 136,806 to 137,527 | 0.47 | 0.70 | 100.00% |
| path+query | salama:old | 63,970 | 63,351 to 64,049 | 0.19 | 23.31 | 100.00% |
| plaintext | fastapi-uvicorn | 14,268 | 14,174 to 14,287 | 4.49 | 4.72 | 100.00% |
| plaintext | fastapi-granian | 14,247 | 13,979 to 14,268 | 4.45 | 5.20 | 100.00% |
| plaintext | salama | 177,763 | 176,425 to 179,650 | 0.36 | 0.53 | 100.00% |
| plaintext | salama:old | 67,898 | 67,590 to 69,665 | 0.70 | 9.11 | 100.00% |

### middleware: Python 3.14.11 GIL, 2 CPUs, 64 connections, 3 x 6 s

| test | server | req/s | lowest to highest | p50 ms | p99 ms | ok |
|---|---|---:|---:|---:|---:|---:|
| json | fastapi-uvicorn | 11,955 | 11,478 to 12,029 | 5.25 | 6.21 | 100.00% |
| json | salama-workers | 48,534 | 43,468 to 48,988 | 1.23 | 2.65 | 100.00% |

### db: Python 3.14.11 GIL, 2 CPUs, 64 connections, 3 x 6 s

| test | server | req/s | lowest to highest | p50 ms | p99 ms | ok |
|---|---|---:|---:|---:|---:|---:|
| db-20-rows | fastapi-uvicorn | 8,230 | 8,184 to 8,379 | 7.86 | 12.47 | 100.00% |
| db-20-rows | fastapi-granian | 8,701 | 8,684 to 8,726 | 6.80 | 14.37 | 100.00% |
| db-20-rows | salama-workers | 10,652 | 10,625 to 10,664 | 7.03 | 13.53 | 100.00% |
| db-20-rows | salama-workers:old | 10,425 | 10,378 to 10,457 | 5.73 | 13.35 | 100.00% |
| db-single-row | fastapi-uvicorn | 10,242 | 9,845 to 10,262 | 6.39 | 9.18 | 100.00% |
| db-single-row | fastapi-granian | 10,241 | 10,208 to 10,306 | 5.87 | 12.40 | 100.00% |
| db-single-row | salama-workers | 15,509 | 15,498 to 15,902 | 4.07 | 7.67 | 100.00% |
| db-single-row | salama-workers:old | 14,601 | 14,593 to 14,964 | 4.11 | 10.99 | 100.00% |

### plain: Python 3.14.11 GIL, 2 CPUs, 64 connections, 3 x 6 s

| test | server | req/s | lowest to highest | p50 ms | p99 ms | ok |
|---|---|---:|---:|---:|---:|---:|
| body-validation | fastapi-uvicorn | 21,995 | 21,547 to 22,157 | 2.87 | 5.60 | 100.00% |
| body-validation | fastapi-granian | 17,608 | 17,486 to 17,785 | 3.41 | 6.78 | 100.00% |
| body-validation | salama-workers | 149,767 | 147,315 to 154,460 | 0.37 | 0.75 | 100.00% |
| body-validation | salama-workers:old | 65,198 | 64,786 to 67,364 | 0.51 | 5.66 | 100.00% |
| json | fastapi-uvicorn | 31,489 | 31,104 to 31,644 | 2.01 | 3.91 | 100.00% |
| json | fastapi-granian | 32,213 | 31,754 to 32,470 | 1.92 | 4.13 | 100.00% |
| json | salama-workers | 265,204 | 260,075 to 266,753 | 0.25 | 0.34 | 100.00% |
| json | salama-workers:old | 122,603 | 120,742 to 123,169 | 0.21 | 7.61 | 100.00% |
| path+query | fastapi-uvicorn | 23,501 | 23,151 to 23,621 | 2.70 | 5.25 | 100.00% |
| path+query | fastapi-granian | 23,994 | 23,989 to 24,166 | 2.61 | 5.19 | 100.00% |
| path+query | salama-workers | 227,155 | 226,156 to 227,351 | 0.29 | 0.36 | 100.00% |
| path+query | salama-workers:old | 100,555 | 99,899 to 102,409 | 0.20 | 8.65 | 100.00% |
| plaintext | fastapi-uvicorn | 31,731 | 30,989 to 31,947 | 1.99 | 3.89 | 100.00% |
| plaintext | fastapi-granian | 32,194 | 31,951 to 32,746 | 1.91 | 4.13 | 100.00% |
| plaintext | salama-workers | 270,033 | 266,697 to 271,504 | 0.25 | 0.31 | 100.00% |
| plaintext | salama-workers:old | 125,883 | 125,797 to 135,940 | 0.23 | 6.75 | 100.00% |
