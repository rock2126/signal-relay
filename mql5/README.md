# RelayBridge EA for MetaTrader 5

v4 file-protocol bridge: the EA and the relay agent communicate through four
shared files under the terminal's `MQL5/Files/` directory. No WebRequest, no
network permissions needed.

| File | Writer | Purpose |
|------|--------|---------|
| `relay_cmd.json` | relay | Pending command (atomic write: tmp → rename) |
| `relay_result.json` | EA | Command execution result |
| `relay_hb.json` | EA | Heartbeat + account/position snapshot (every `HeartbeatS` s) |
| `relay_evt.jsonl` | EA | Append-only close events (from `OnTrade`) |

## Install

1. Copy both files into MT5 `MQL5/Experts/` directory:

       cp mql5/json_helper.mqh "MT5_PATH/MQL5/Experts/"
       cp mql5/RelayBridge.mq5 "MT5_PATH/MQL5/Experts/"

   macOS (Wine build) `MT5_PATH`:
   `~/Library/Application Support/net.metaquotes.wine.metatrader5/drive_c/Program Files/MetaTrader 5`

   Windows: `%APPDATA%\MetaQuotes\Terminal\<instance>\MQL5\Experts\`

2. Open MetaEditor (F4 in MT5), open `RelayBridge.mq5`, compile (F7) — expect
   `0 errors`.

3. Attach EA to the traded symbol's chart (drag from Navigator > Expert
   Advisors), make sure the **Algo Trading** toolbar button is green, and set
   inputs:

   | Input | Default | Description |
   |-------|---------|-------------|
   | TimerMs | 200 | command poll interval (ms) |
   | HeartbeatS | 5 | heartbeat write interval (s) |
   | Magic | 234000 | EA order magic number — must match `executor.mt5.magic` |

4. In the relay worker config set `executor.mt5.ea_bridge: true`. Leave
   `ea_bridge_dir` empty for auto-detection (or use the Config page's
   "自动检测" button / `scripts/find_mt5_bridge_dir.py`).

5. Start the relay agent (`python main.py --config configs/config.worker.yaml`).

## Verify

- MT5 Experts tab shows the EA started; chart top-right shows a smiley
- `relay_hb.json` appears under `MQL5/Files/` and its timestamp refreshes
- relay logs show `MT5 EA: connected (heartbeat fresh)`
- Place a test trade via the admin Chat page and confirm execution
