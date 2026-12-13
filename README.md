# FabLink — SECS/GEM Equipment Simulator & Host

A SECS/GEM equipment simulator and host built on 30 years of experience in
equipment software and factory automation (SECS/GEM, EDA, recipe management,
MTTR reduction) at Applied Materials (1995–2025).

Four simulated etch tools (ETCH-01 to ETCH-04) talk to a host over HSMS,
covering the message flows a real fab host handles every day:

- S1F13 establish communications, S1F3 status variable polling (SVID 101–104)
- S2F41 remote commands (START/STOP) with HCACK handling
- S5F1 alarm reports (5 alarm types), S6F11 collection events (CEID 100/101)
- S7 process programs: list (S7F19), upload (S7F5), download (S7F3), delete (S7F17)
- Host watchdog and heartbeat, fail-soft SQLite event store
- Control panel plus start_all/stop_all scripts for the full 4-tool setup

Companion project: [fab-dashboard](https://github.com/swpark-21/fab-dashboard),
a live Streamlit dashboard reading the FabLink event database.

## Run

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install secsgem
./start_all.sh