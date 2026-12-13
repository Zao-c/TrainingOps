| Mode | Exact model + alarm | Clear exact | Complex exact | Negative blocked | Negative false passes | Mean ms | VLM requests | Unavailable | Total VLM tokens | Token savings vs VLM only | Est. cost |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| ocr_only | 133/160 (83.1%) | 40/40 (100.0%) | 93/120 (77.5%) | 40/40 (100.0%) | 0/40 (0.0%) | 1544.3 | 0/200 (0.0%) | 0 | 0 | 100.0% | 0 |
| vlm_only | 160/160 (100.0%) | 40/40 (100.0%) | 120/120 (100.0%) | 40/40 (100.0%) | 0/40 (0.0%) | 8263.0 | 184/200 (92.0%) | 0 | 118816 | 0.0% | n/a |
| cascade | 159/160 (99.4%) | 40/40 (100.0%) | 119/120 (99.2%) | 40/40 (100.0%) | 0/40 (0.0%) | 3719.1 | 50/200 (25.0%) | 0 | 31680 | 73.3% | n/a |
