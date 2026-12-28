# Benchmark on GitHub, salama 0.0.16

salama 0.0.16 (commit 77f8446) against FastAPI with uvicorn and with Granian, and against salama 0.0.15 (`:old`), made by
[`bench.yml`](../.github/workflows/bench.yml) on 28 December 2026: [run 52359391418](https://github.com/protocal8893/salama/actions/runs/52359391418). Every job gets a machine of its
own, with a CPU that can be slower or faster: only compare the servers of one Python version. The server has 2 CPUs, the load
generator the others; Postgres has one.

### middleware: Python 3.14.11 GIL, 2 CPUs, 64 connections, 3 x 6 s

| test | server | req/s | lowest to highest | p50 ms | p99 ms | ok |
|---|---|---:|---:|---:|---:|---:|
| json | fastapi-uvicorn | 7,911 | 7,889 to 8,009 | 7.96 | 8.88 | 100.00% |
| json | salama-workers | 31,058 | 30,648 to 31,179 | 2.10 | 3.04 | 100.00% |

### db: Python 3.14.11 GIL, 2 CPUs, 64 connections, 3 x 6 s

| test | server | req/s | lowest to highest | p50 ms | p99 ms | ok |
|---|---|---:|---:|---:|---:|---:|
| db-20-rows | fastapi-uvicorn | 6,487 | 6,412 to 6,505 | 9.80 | 13.39 | 100.00% |
| db-20-rows | fastapi-granian | 6,285 | 6,237 to 6,298 | 9.87 | 18.43 | 100.00% |
| db-20-rows | salama-workers | 9,694 | 9,411 to 9,795 | 6.70 | 12.65 | 100.00% |
| db-20-rows | salama-workers:old | 9,639 | 9,282 to 9,665 | 6.35 | 14.77 | 100.00% |
| db-single-row | fastapi-uvicorn | 7,498 | 7,463 to 7,671 | 8.48 | 10.84 | 100.00% |
| db-single-row | fastapi-granian | 7,062 | 6,866 to 7,168 | 8.78 | 18.92 | 100.00% |
| db-single-row | salama-workers | 13,753 | 13,627 to 13,771 | 4.55 | 8.28 | 100.00% |
| db-single-row | salama-workers:old | 13,791 | 13,445 to 13,872 | 4.67 | 7.36 | 100.00% |

### plain: Python 3.14.11 GIL, 2 CPUs, 64 connections, 3 x 6 s

| test | server | req/s | lowest to highest | p50 ms | p99 ms | ok |
|---|---|---:|---:|---:|---:|---:|
| body-validation | fastapi-uvicorn | 11,948 | 11,900 to 12,047 | 5.33 | 10.15 | 100.00% |
| body-validation | fastapi-granian | 9,429 | 9,428 to 9,443 | 6.87 | 8.52 | 100.00% |
| body-validation | salama-workers | 90,373 | 88,063 to 92,398 | 0.73 | 0.88 | 100.00% |
| body-validation | salama-workers:old | 66,211 | 63,053 to 66,763 | 0.98 | 1.17 | 100.00% |
| json | fastapi-uvicorn | 17,108 | 16,891 to 17,146 | 3.77 | 6.87 | 100.00% |
| json | fastapi-granian | 16,192 | 15,316 to 16,300 | 3.96 | 4.58 | 100.00% |
| json | salama-workers | 139,278 | 138,731 to 139,828 | 0.47 | 0.58 | 100.00% |
| json | salama-workers:old | 140,319 | 138,043 to 140,353 | 0.47 | 0.56 | 100.00% |
| path+query | fastapi-uvicorn | 12,842 | 12,653 to 12,891 | 4.96 | 9.52 | 100.00% |
| path+query | fastapi-granian | 12,295 | 11,708 to 12,325 | 5.20 | 5.88 | 100.00% |
| path+query | salama-workers | 115,410 | 115,244 to 118,273 | 0.56 | 0.65 | 100.00% |
| path+query | salama-workers:old | 112,656 | 110,637 to 112,795 | 0.58 | 0.69 | 100.00% |
| plaintext | fastapi-uvicorn | 17,176 | 17,161 to 17,247 | 3.64 | 7.23 | 100.00% |
| plaintext | fastapi-granian | 16,295 | 15,749 to 16,311 | 3.91 | 4.82 | 100.00% |
| plaintext | salama-workers | 143,583 | 139,363 to 146,387 | 0.45 | 0.56 | 100.00% |
| plaintext | salama-workers:old | 144,488 | 143,835 to 145,841 | 0.45 | 0.53 | 100.00% |

### middleware: Python 3.14.11 free-threaded, 2 CPUs, 64 connections, 3 x 6 s

| test | server | req/s | lowest to highest | p50 ms | p99 ms | ok |
|---|---|---:|---:|---:|---:|---:|
| json | fastapi-uvicorn | 5,284 | 5,086 to 5,295 | 11.96 | 13.29 | 100.00% |
| json | salama | 11,691 | 11,625 to 11,930 | 5.05 | 13.28 | 100.00% |

### db: Python 3.14.11 free-threaded, 2 CPUs, 64 connections, 3 x 6 s

| test | server | req/s | lowest to highest | p50 ms | p99 ms | ok |
|---|---|---:|---:|---:|---:|---:|
| db-20-rows | fastapi-uvicorn | 3,766 | 3,735 to 3,847 | 17.01 | 21.14 | 100.00% |
| db-20-rows | fastapi-granian | 3,607 | 3,572 to 3,614 | 16.00 | 46.52 | 100.00% |
| db-20-rows | salama | 6,052 | 5,894 to 6,270 | 10.42 | 19.92 | 100.00% |
| db-20-rows | salama:old | 6,149 | 5,947 to 6,242 | 10.34 | 18.28 | 100.00% |
| db-single-row | fastapi-uvicorn | 4,285 | 4,283 to 4,308 | 14.86 | 18.19 | 100.00% |
| db-single-row | fastapi-granian | 4,030 | 4,001 to 4,121 | 15.11 | 34.09 | 100.00% |
| db-single-row | salama | 7,687 | 7,641 to 7,697 | 8.14 | 14.18 | 100.00% |
| db-single-row | salama:old | 7,685 | 7,679 to 7,750 | 8.15 | 14.19 | 100.00% |

### plain: Python 3.14.11 free-threaded, 2 CPUs, 64 connections, 3 x 6 s

| test | server | req/s | lowest to highest | p50 ms | p99 ms | ok |
|---|---|---:|---:|---:|---:|---:|
| body-validation | fastapi-uvicorn | 7,781 | 7,696 to 7,795 | 8.13 | 15.95 | 100.00% |
| body-validation | fastapi-granian | 6,418 | 6,411 to 6,518 | 9.43 | 16.73 | 100.00% |
| body-validation | salama | 60,647 | 60,480 to 62,082 | 1.05 | 1.78 | 100.00% |
| body-validation | salama:old | 39,974 | 39,500 to 40,260 | 1.62 | 2.68 | 100.00% |
| json | fastapi-uvicorn | 10,425 | 10,240 to 10,503 | 6.03 | 11.92 | 100.00% |
| json | fastapi-granian | 9,079 | 8,883 to 9,468 | 6.78 | 9.46 | 100.00% |
| json | salama | 106,606 | 106,507 to 108,063 | 0.59 | 0.91 | 100.00% |
| json | salama:old | 106,604 | 104,873 to 108,290 | 0.60 | 0.93 | 100.00% |
| path+query | fastapi-uvicorn | 8,152 | 8,101 to 8,176 | 7.76 | 15.12 | 100.00% |
| path+query | fastapi-granian | 7,180 | 7,097 to 7,376 | 8.68 | 9.65 | 100.00% |
| path+query | salama | 83,460 | 79,975 to 83,613 | 0.77 | 1.16 | 100.00% |
| path+query | salama:old | 79,109 | 78,805 to 79,381 | 0.81 | 1.26 | 100.00% |
| plaintext | fastapi-uvicorn | 10,549 | 10,457 to 10,559 | 5.98 | 11.73 | 100.00% |
| plaintext | fastapi-granian | 9,128 | 8,933 to 9,497 | 7.02 | 8.18 | 100.00% |
| plaintext | salama | 111,424 | 106,384 to 113,777 | 0.56 | 0.87 | 100.00% |
| plaintext | salama:old | 111,418 | 109,496 to 112,202 | 0.57 | 0.87 | 100.00% |
