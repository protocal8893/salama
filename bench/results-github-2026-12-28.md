# Benchmark on GitHub, 28 December 2026

salama 0.0.14 against FastAPI with uvicorn and with Granian, and against salama 0.0.1 (`:old`), made by
[`bench.yml`](../.github/workflows/bench.yml). Every job gets a machine of its own, with a CPU that can be slower or faster:
only compare the servers of one table. The server has 2 CPUs, the load generator the others; Postgres has one.

The Granian numbers of the Postgres test on free-threaded Python are wrong: our FastAPI app shared one connection pool
between Granian's event loops.

The Postgres numbers of FastAPI, with both servers and on both Pythons, are too low: its `get_pool` dependency was a `def`,
which FastAPI runs in a thread pool on every request. Both are fixed since, and will be measured again.

## Second run ([https://github.com/protocal8893/salama/actions/runs/52252487274](https://github.com/protocal8893/salama/actions/runs/52252487274))

### middleware: Python 3.14.11 free-threaded, 2 CPUs, 64 connections, 3 x 6 s

| test | server | req/s | lowest to highest | p50 ms | p99 ms | ok |
|---|---|---:|---:|---:|---:|---:|
| json | fastapi-uvicorn | 6,177 | 5,893 to 6,256 | 10.40 | 10.81 | 100.00% |
| json | salama | 18,121 | 18,023 to 18,200 | 3.32 | 8.43 | 100.00% |

### db: Python 3.14.11 free-threaded, 2 CPUs, 64 connections, 3 x 6 s

| test | server | req/s | lowest to highest | p50 ms | p99 ms | ok |
|---|---|---:|---:|---:|---:|---:|
| db-20-rows | fastapi-uvicorn | 3,000 | 2,955 to 3,181 | 19.67 | 87.92 | 100.00% |
| db-20-rows | fastapi-granian | 2,319 | 2,319 to 2,319 | 11.80 | 16.03 | 99.55% |
| db-20-rows | salama | 9,616 | 9,597 to 9,643 | 5.85 | 24.29 | 100.00% |
| db-20-rows | salama:old | 9,720 | 9,672 to 9,765 | 5.85 | 22.12 | 100.00% |
| db-single-row | fastapi-uvicorn | 3,232 | 3,130 to 3,287 | 18.10 | 94.53 | 100.00% |
| db-single-row | fastapi-granian | 372 | 25 to 2,587 | 32.64 | 130.97 | 24.61% |
| db-single-row | salama | 11,703 | 11,367 to 11,928 | 5.04 | 18.01 | 100.00% |
| db-single-row | salama:old | 12,034 | 11,914 to 12,109 | 4.95 | 17.33 | 100.00% |

### plain: Python 3.14.11 free-threaded, 2 CPUs, 64 connections, 3 x 6 s

| test | server | req/s | lowest to highest | p50 ms | p99 ms | ok |
|---|---|---:|---:|---:|---:|---:|
| body-validation | fastapi-uvicorn | 9,982 | 9,960 to 10,065 | 6.37 | 6.68 | 100.00% |
| body-validation | fastapi-granian | 9,095 | 9,052 to 9,109 | 6.86 | 11.01 | 100.00% |
| body-validation | salama | 54,063 | 53,944 to 56,886 | 0.38 | 30.02 | 100.00% |
| body-validation | salama:old | 53,586 | 53,031 to 54,399 | 0.35 | 27.38 | 100.00% |
| json | fastapi-uvicorn | 14,234 | 14,097 to 14,234 | 4.49 | 4.67 | 100.00% |
| json | fastapi-granian | 13,949 | 13,895 to 14,012 | 4.60 | 5.19 | 100.00% |
| json | salama | 66,595 | 65,316 to 71,139 | 0.60 | 14.72 | 100.00% |
| json | salama:old | 68,212 | 67,503 to 69,970 | 0.59 | 12.65 | 100.00% |
| path+query | fastapi-uvicorn | 10,471 | 10,451 to 10,627 | 6.10 | 6.42 | 100.00% |
| path+query | fastapi-granian | 10,210 | 10,186 to 10,334 | 6.20 | 7.89 | 100.00% |
| path+query | salama | 64,782 | 61,222 to 64,795 | 0.18 | 23.76 | 100.00% |
| path+query | salama:old | 66,425 | 66,146 to 66,734 | 0.17 | 23.24 | 100.00% |
| plaintext | fastapi-uvicorn | 14,283 | 14,164 to 14,304 | 4.48 | 4.64 | 100.00% |
| plaintext | fastapi-granian | 14,074 | 14,029 to 14,117 | 4.09 | 6.01 | 100.00% |
| plaintext | salama | 68,268 | 66,826 to 70,454 | 0.68 | 11.04 | 100.00% |
| plaintext | salama:old | 69,010 | 68,056 to 69,591 | 0.74 | 7.69 | 100.00% |

### middleware: Python 3.14.11 GIL, 2 CPUs, 64 connections, 3 x 6 s

| test | server | req/s | lowest to highest | p50 ms | p99 ms | ok |
|---|---|---:|---:|---:|---:|---:|
| json | fastapi-uvicorn | 6,134 | 5,943 to 6,168 | 10.22 | 12.68 | 100.00% |
| json | salama-workers | 27,599 | 27,287 to 27,653 | 2.16 | 4.67 | 100.00% |

### db: Python 3.14.11 GIL, 2 CPUs, 64 connections, 3 x 6 s

| test | server | req/s | lowest to highest | p50 ms | p99 ms | ok |
|---|---|---:|---:|---:|---:|---:|
| db-20-rows | fastapi-uvicorn | 4,172 | 4,027 to 4,184 | 15.33 | 19.05 | 100.00% |
| db-20-rows | fastapi-granian | 4,382 | 4,286 to 4,411 | 14.54 | 21.08 | 100.00% |
| db-20-rows | salama-workers | 10,208 | 9,958 to 10,224 | 5.37 | 19.56 | 100.00% |
| db-20-rows | salama-workers:old | 10,046 | 9,725 to 10,293 | 5.06 | 26.54 | 100.00% |
| db-single-row | fastapi-uvicorn | 4,519 | 4,513 to 4,554 | 14.12 | 16.76 | 100.00% |
| db-single-row | fastapi-granian | 4,786 | 4,738 to 4,867 | 13.19 | 19.09 | 100.00% |
| db-single-row | salama-workers | 13,215 | 12,957 to 13,240 | 4.71 | 10.09 | 100.00% |
| db-single-row | salama-workers:old | 12,988 | 12,642 to 13,269 | 4.42 | 16.04 | 100.00% |

### plain: Python 3.14.11 GIL, 2 CPUs, 64 connections, 3 x 6 s

| test | server | req/s | lowest to highest | p50 ms | p99 ms | ok |
|---|---|---:|---:|---:|---:|---:|
| body-validation | fastapi-uvicorn | 10,865 | 10,611 to 10,882 | 5.89 | 7.84 | 100.00% |
| body-validation | fastapi-granian | 9,331 | 9,108 to 9,524 | 6.76 | 9.52 | 100.00% |
| body-validation | salama-workers | 38,837 | 36,402 to 41,515 | 0.65 | 12.80 | 100.00% |
| body-validation | salama-workers:old | 40,850 | 40,083 to 41,395 | 0.64 | 12.24 | 100.00% |
| json | fastapi-uvicorn | 15,090 | 14,872 to 15,146 | 4.21 | 6.62 | 100.00% |
| json | fastapi-granian | 15,958 | 15,712 to 16,318 | 3.61 | 5.58 | 100.00% |
| json | salama-workers | 72,037 | 67,171 to 72,968 | 0.35 | 11.15 | 100.00% |
| json | salama-workers:old | 73,648 | 70,123 to 74,093 | 0.35 | 11.28 | 100.00% |
| path+query | fastapi-uvicorn | 11,397 | 11,140 to 11,442 | 5.62 | 6.73 | 100.00% |
| path+query | fastapi-granian | 11,566 | 11,558 to 11,622 | 5.32 | 6.61 | 100.00% |
| path+query | salama-workers | 58,428 | 56,893 to 61,437 | 0.37 | 14.20 | 100.00% |
| path+query | salama-workers:old | 60,702 | 60,449 to 61,997 | 0.40 | 13.20 | 100.00% |
| plaintext | fastapi-uvicorn | 15,167 | 14,887 to 15,190 | 4.21 | 5.66 | 100.00% |
| plaintext | fastapi-granian | 15,855 | 15,771 to 15,868 | 3.83 | 5.60 | 100.00% |
| plaintext | salama-workers | 74,363 | 69,286 to 77,768 | 0.39 | 10.17 | 100.00% |
| plaintext | salama-workers:old | 75,510 | 75,075 to 78,275 | 0.37 | 9.83 | 100.00% |

[exited with code 0]

## First run ([https://github.com/protocal8893/salama/actions/runs/52249789650](https://github.com/protocal8893/salama/actions/runs/52249789650))

### middleware: Python 3.14.11 GIL, 2 CPUs, 64 connections, 3 x 6 s

| test | server | req/s | lowest to highest | p50 ms | p99 ms | ok |
|---|---|---:|---:|---:|---:|---:|
| json | fastapi-uvicorn | 11,972 | 11,877 to 12,166 | 5.21 | 5.92 | 100.00% |
| json | salama-workers | 47,001 | 44,461 to 48,649 | 1.16 | 3.15 | 100.00% |

### db: Python 3.14.11 GIL, 2 CPUs, 64 connections, 3 x 6 s

| test | server | req/s | lowest to highest | p50 ms | p99 ms | ok |
|---|---|---:|---:|---:|---:|---:|
| db-20-rows | fastapi-uvicorn | 6,583 | 6,583 to 6,723 | 9.37 | 12.40 | 100.00% |
| db-20-rows | fastapi-granian | 7,010 | 6,923 to 7,174 | 8.66 | 18.67 | 100.00% |
| db-20-rows | salama-workers | 10,503 | 10,398 to 10,574 | 5.60 | 13.84 | 100.00% |
| db-20-rows | salama-workers:old | 10,441 | 10,407 to 10,449 | 5.71 | 13.84 | 100.00% |
| db-single-row | fastapi-uvicorn | 7,866 | 7,854 to 7,954 | 8.13 | 9.59 | 100.00% |
| db-single-row | fastapi-granian | 8,042 | 8,012 to 8,078 | 7.64 | 15.06 | 100.00% |
| db-single-row | salama-workers | 14,863 | 14,669 to 14,976 | 3.98 | 13.56 | 100.00% |
| db-single-row | salama-workers:old | 14,897 | 14,876 to 14,985 | 4.13 | 11.80 | 100.00% |

### plain: Python 3.14.11 GIL, 2 CPUs, 64 connections, 3 x 6 s

| test | server | req/s | lowest to highest | p50 ms | p99 ms | ok |
|---|---|---:|---:|---:|---:|---:|
| body-validation | fastapi-uvicorn | 22,025 | 21,633 to 22,120 | 2.91 | 3.52 | 100.00% |
| body-validation | fastapi-granian | 17,882 | 17,526 to 17,900 | 3.41 | 6.67 | 100.00% |
| body-validation | salama-workers | 65,582 | 51,627 to 67,612 | 0.50 | 6.35 | 100.00% |
| body-validation | salama-workers:old | 67,726 | 63,591 to 67,915 | 0.51 | 5.34 | 100.00% |
| json | fastapi-uvicorn | 31,437 | 31,066 to 31,537 | 2.01 | 3.90 | 100.00% |
| json | fastapi-granian | 32,094 | 32,068 to 32,954 | 1.91 | 4.03 | 100.00% |
| json | salama-workers | 122,652 | 115,591 to 123,618 | 0.21 | 7.54 | 100.00% |
| json | salama-workers:old | 126,780 | 124,617 to 129,761 | 0.19 | 7.39 | 100.00% |
| path+query | fastapi-uvicorn | 23,419 | 23,100 to 23,460 | 2.73 | 4.95 | 100.00% |
| path+query | fastapi-granian | 24,282 | 24,273 to 24,345 | 2.60 | 4.87 | 100.00% |
| path+query | salama-workers | 101,563 | 82,678 to 102,001 | 0.19 | 8.65 | 100.00% |
| path+query | salama-workers:old | 104,020 | 101,788 to 108,179 | 0.17 | 8.71 | 100.00% |
| plaintext | fastapi-uvicorn | 31,848 | 31,302 to 31,948 | 2.02 | 3.66 | 100.00% |
| plaintext | fastapi-granian | 32,763 | 32,596 to 33,220 | 1.91 | 3.71 | 100.00% |
| plaintext | salama-workers | 128,532 | 115,906 to 132,489 | 0.22 | 6.56 | 100.00% |
| plaintext | salama-workers:old | 132,581 | 130,324 to 133,675 | 0.19 | 6.59 | 100.00% |

### plain: Python 3.14.11 free-threaded, 2 CPUs, 64 connections, 3 x 6 s

| test | server | req/s | lowest to highest | p50 ms | p99 ms | ok |
|---|---|---:|---:|---:|---:|---:|
| body-validation | fastapi-uvicorn | 7,740 | 7,693 to 7,767 | 8.22 | 16.07 | 100.00% |
| body-validation | fastapi-granian | 6,398 | 6,343 to 6,400 | 10.07 | 15.05 | 100.00% |
| body-validation | salama | 27,037 | 26,584 to 27,426 | 0.27 | 35.11 | 100.00% |
| body-validation | salama:old | 28,575 | 27,791 to 29,368 | 0.29 | 35.79 | 100.00% |
| json | fastapi-uvicorn | 10,314 | 10,182 to 10,371 | 6.12 | 12.02 | 100.00% |
| json | fastapi-granian | 9,163 | 9,028 to 9,246 | 6.90 | 8.54 | 100.00% |
| json | salama | 42,177 | 42,123 to 42,788 | 0.21 | 16.34 | 100.00% |
| json | salama:old | 43,831 | 43,766 to 43,864 | 0.21 | 15.97 | 100.00% |
| path+query | fastapi-uvicorn | 8,083 | 8,064 to 8,090 | 7.84 | 15.27 | 100.00% |
| path+query | fastapi-granian | 7,143 | 7,110 to 7,285 | 8.79 | 10.11 | 100.00% |
| path+query | salama | 36,982 | 36,613 to 37,125 | 0.22 | 20.55 | 100.00% |
| path+query | salama:old | 37,801 | 37,544 to 38,138 | 0.21 | 20.54 | 100.00% |
| plaintext | fastapi-uvicorn | 10,352 | 10,280 to 10,353 | 6.10 | 11.98 | 100.00% |
| plaintext | fastapi-granian | 9,158 | 9,062 to 9,351 | 7.03 | 8.78 | 100.00% |
| plaintext | salama | 43,267 | 43,233 to 44,048 | 0.21 | 15.60 | 100.00% |
| plaintext | salama:old | 45,110 | 44,960 to 45,474 | 0.21 | 15.43 | 100.00% |
