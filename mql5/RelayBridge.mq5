//+------------------------------------------------------------------+
//|                                                  RelayBridge.mq5 |
//|                              Relay v4 File-Protocol EA for MT5    |
//+------------------------------------------------------------------+
#property strict
#property description "Relay Bridge EA — connects macOS MT5 (Wine) to relay agent via shared files"
#property version "4.0"

#include "json_helper.mqh"

// ── File constants ──────────────────────────────────────────────────
#define CMD_FILE    "relay_cmd.json"
#define RESULT_FILE "relay_result.json"
#define HB_FILE     "relay_hb.json"
#define EVT_FILE    "relay_evt.jsonl"

// ── Inputs ────────────────────────────────────────────────────────
input int   TimerMs       = 200;        // poll interval (ms)
input int   HeartbeatS    = 5;          // heartbeat push interval (s)
input ulong Magic         = 234000;     // magic number for EA orders

// ── Globals ───────────────────────────────────────────────────────
uint     g_last_hb_tick   = 0;           // GetTickCount() at last heartbeat push
datetime g_last_trade_ts  = 0;           // last deal_time processed (dedup)

// ── JSON building helpers ─────────────────────────────────────────

string _JsonEscape(string s) {
    // Simple JSON string escape — replace backslash and double-quote
    string result = "";
    for(int i = 0; i < StringLen(s); i++) {
        if(s[i] == '"') result += "\\\"";
        else if(s[i] == '\\') result += "\\\\";
        else if(s[i] == '\n') result += "\\n";
        else if(s[i] == '\r') result += "\\r";
        else if(s[i] == '\t') result += "\\t";
        else result += CharToString((uchar)s[i]);
    }
    return result;
}

// ── Type mappers ──────────────────────────────────────────────────

int _MapOrderType(string type_str) {
    if(type_str == "buy")   return ORDER_TYPE_BUY;
    if(type_str == "sell")  return ORDER_TYPE_SELL;
    return -1;
}

int _MapPendingType(string type_str) {
    if(type_str == "buy_limit")   return ORDER_TYPE_BUY_LIMIT;
    if(type_str == "sell_limit")  return ORDER_TYPE_SELL_LIMIT;
    if(type_str == "buy_stop")    return ORDER_TYPE_BUY_STOP;
    if(type_str == "sell_stop")   return ORDER_TYPE_SELL_STOP;
    return -1;
}

ENUM_ORDER_TYPE_FILLING _GetSymbolFilling(string symbol) {
    int mode = (int)SymbolInfoInteger(symbol, SYMBOL_FILLING_MODE);
    if((mode & SYMBOL_FILLING_FOK) != 0) return ORDER_FILLING_FOK;
    if((mode & SYMBOL_FILLING_IOC) != 0) return ORDER_FILLING_IOC;
    return ORDER_FILLING_RETURN;
}

int _MapFilling(string fill_str) {
    if(fill_str == "ioc")    return ORDER_FILLING_IOC;
    if(fill_str == "return") return ORDER_FILLING_RETURN;
    return ORDER_FILLING_FOK;  // default
}

string _OrderTypeToString(int otype) {
    switch(otype) {
        case ORDER_TYPE_BUY:        return "buy";
        case ORDER_TYPE_SELL:       return "sell";
        case ORDER_TYPE_BUY_LIMIT:  return "buy_limit";
        case ORDER_TYPE_SELL_LIMIT: return "sell_limit";
        case ORDER_TYPE_BUY_STOP:   return "buy_stop";
        case ORDER_TYPE_SELL_STOP:  return "sell_stop";
    }
    return "unknown";
}

string _DealReasonToString(long reason) {
    switch(reason) {
        case 0:  return "手动";       // DEAL_REASON_CLIENT
        case 1:  return "手动";       // DEAL_REASON_MOBILE
        case 2:  return "手动";       // DEAL_REASON_WEB
        case 3:  return "EA/系统";    // DEAL_REASON_EXPERT
        case 4:  return "止损";       // DEAL_REASON_SL
        case 5:  return "止盈";       // DEAL_REASON_TP
        case 6:  return "强平";       // DEAL_REASON_SO
        case 7:  return "展期";       // DEAL_REASON_ROLLOVER
        case 8:  return "维持保证金"; // DEAL_REASON_VMARGIN
        case 9:  return "拆分";       // DEAL_REASON_SPLIT
    }
    return "其他(" + IntegerToString(reason) + ")";
}

// ── Trade action: DoOrderSend ─────────────────────────────────────

string DoOrderSend(string id, string symbol, int order_type, double volume,
                   double sl, double tp, ulong magic, string comment, int filling) {
    MqlTradeRequest req = {};
    MqlTradeResult  res = {};

    req.action    = TRADE_ACTION_DEAL;
    req.symbol    = symbol;
    req.type      = (ENUM_ORDER_TYPE)order_type;
    req.volume    = volume;
    req.magic     = magic;
    req.comment   = comment;
    req.deviation = 20;
    req.type_filling = _GetSymbolFilling(req.symbol);
    req.type_time = ORDER_TIME_GTC;

    if(sl > 0) req.sl = sl;
    if(tp > 0) req.tp = tp;

    // Get current price
    MqlTick tick;
    if(SymbolInfoTick(symbol, tick)) {
        if(order_type == ORDER_TYPE_BUY)
            req.price = tick.ask;
        else
            req.price = tick.bid;
    }

    if(!OrderSend(req, res)) {
        int err = GetLastError();
        return "{\"id\":\"" + id + "\",\"success\":false,"
               "\"data\":{},\"error\":\"OrderSend failed, error=" + IntegerToString(err) + "\"}";
    }

    return "{\"id\":\"" + id + "\",\"success\":" + (res.retcode == TRADE_RETCODE_DONE ? "true" : "false") + ","
           "\"data\":{\"ticket\":" + IntegerToString(res.order) + ","
           "\"retcode\":" + IntegerToString(res.retcode) + ","
           "\"price\":" + DoubleToString(res.price, 2) + ","
           "\"volume\":" + DoubleToString(res.volume, 2) + "},"
           "\"error\":" + (res.retcode == TRADE_RETCODE_DONE ? "null" : "\"" + _JsonEscape(res.comment) + "\"") + "}";
}

// ── Trade action: DoOrderClose ────────────────────────────────────

string DoOrderClose(string id, ulong ticket, double volume) {
    if(!PositionSelectByTicket(ticket)) {
        return "{\"id\":\"" + id + "\",\"success\":false,"
               "\"data\":{},\"error\":\"Position not found: " + IntegerToString(ticket) + "\"}";
    }

    string symbol    = PositionGetString(POSITION_SYMBOL);
    long   pos_type  = PositionGetInteger(POSITION_TYPE);
    double pos_vol   = PositionGetDouble(POSITION_VOLUME);

    double close_vol = (volume > 0 && volume < pos_vol) ? volume : pos_vol;
    int close_type   = (pos_type == POSITION_TYPE_BUY) ? ORDER_TYPE_SELL : ORDER_TYPE_BUY;

    MqlTradeRequest req = {};
    MqlTradeResult  res = {};

    req.action    = TRADE_ACTION_DEAL;
    req.symbol    = symbol;
    req.volume    = close_vol;
    req.type      = (ENUM_ORDER_TYPE)close_type;
    req.position  = ticket;
    req.deviation = 20;
    req.type_filling = _GetSymbolFilling(req.symbol);
    req.type_time = ORDER_TIME_GTC;

    MqlTick tick;
    if(SymbolInfoTick(symbol, tick)) {
        req.price = (close_type == ORDER_TYPE_SELL) ? tick.bid : tick.ask;
    }

    if(!OrderSend(req, res)) {
        int err = GetLastError();
        return "{\"id\":\"" + id + "\",\"success\":false,"
               "\"data\":{},\"error\":\"OrderSend failed, error=" + IntegerToString(err) + "\"}";
    }

    return "{\"id\":\"" + id + "\",\"success\":" + (res.retcode == TRADE_RETCODE_DONE ? "true" : "false") + ","
           "\"data\":{\"retcode\":" + IntegerToString(res.retcode) + "},"
           "\"error\":" + (res.retcode == TRADE_RETCODE_DONE ? "null" : "\"" + _JsonEscape(res.comment) + "\"") + "}";
}

// ── Trade action: DoOrderCloseAll ─────────────────────────────────

string DoOrderCloseAll(string id, string symbol, string direction) {
    int total      = PositionsTotal();
    int closed     = 0;
    int attempted  = 0;
    string err_msg = "";

    for(int i = total - 1; i >= 0; i--) {
        ulong ticket = PositionGetTicket(i);
        if(!PositionSelectByTicket(ticket)) continue;

        // Filter by magic (critical: only close EA's own positions)
        if(PositionGetInteger(POSITION_MAGIC) != Magic) continue;

        // Filter by symbol
        string pos_symbol = PositionGetString(POSITION_SYMBOL);
        if(pos_symbol != symbol) continue;

        // Filter by direction
        long pos_type = PositionGetInteger(POSITION_TYPE);
        if(direction == "long" && pos_type != POSITION_TYPE_BUY) continue;
        if(direction == "short" && pos_type != POSITION_TYPE_SELL) continue;

        double pos_vol   = PositionGetDouble(POSITION_VOLUME);
        int close_type   = (pos_type == POSITION_TYPE_BUY) ? ORDER_TYPE_SELL : ORDER_TYPE_BUY;

        MqlTradeRequest req = {};
        MqlTradeResult  res = {};

        req.action    = TRADE_ACTION_DEAL;
        req.symbol    = pos_symbol;
        req.volume    = pos_vol;
        req.type      = (ENUM_ORDER_TYPE)close_type;
        req.position  = ticket;
        req.deviation = 20;
        req.type_filling = _GetSymbolFilling(pos_symbol);
        req.type_time = ORDER_TIME_GTC;

        MqlTick tick;
        if(SymbolInfoTick(pos_symbol, tick)) {
            req.price = (close_type == ORDER_TYPE_SELL) ? tick.bid : tick.ask;
        }

        attempted++;
        if(OrderSend(req, res) && res.retcode == TRADE_RETCODE_DONE) {
            closed++;
        } else if(err_msg == "") {
            err_msg = res.comment;
        }
    }

    if(attempted == 0) {
        return "{\"id\":\"" + id + "\",\"success\":true,"
               "\"data\":{\"closed\":0,\"attempted\":0},"
               "\"error\":null}";
    }

    bool all_closed = (attempted > 0 && closed == attempted);
    string err_field = (err_msg == "") ? "null" : "\"" + _JsonEscape(err_msg) + "\"";
    return "{\"id\":\"" + id + "\",\"success\":" + (all_closed ? "true" : "false") + ","
           "\"data\":{\"closed\":" + IntegerToString(closed) + ",\"attempted\":" + IntegerToString(attempted) + "},"
           "\"error\":" + err_field + "}";
}

// ── Trade action: DoOrderPending ──────────────────────────────────

string DoOrderPending(string id, string symbol, int order_type, double price,
                      double volume, double sl, double tp, ulong magic) {
    MqlTradeRequest req = {};
    MqlTradeResult  res = {};

    req.action    = TRADE_ACTION_PENDING;
    req.symbol    = symbol;
    req.type      = (ENUM_ORDER_TYPE)order_type;
    req.volume    = volume;
    req.price     = price;
    req.magic     = magic;
    req.deviation = 20;
    req.type_filling = _GetSymbolFilling(symbol);
    req.type_time = ORDER_TIME_GTC;

    if(sl > 0) req.sl = sl;
    if(tp > 0) req.tp = tp;

    if(!OrderSend(req, res)) {
        int err = GetLastError();
        return "{\"id\":\"" + id + "\",\"success\":false,"
               "\"data\":{},\"error\":\"OrderSend failed, error=" + IntegerToString(err) + "\"}";
    }

    return "{\"id\":\"" + id + "\",\"success\":" + (res.retcode == TRADE_RETCODE_DONE ? "true" : "false") + ","
           "\"data\":{\"ticket\":" + IntegerToString(res.order) + ","
           "\"retcode\":" + IntegerToString(res.retcode) + "},"
           "\"error\":" + (res.retcode == TRADE_RETCODE_DONE ? "null" : "\"" + _JsonEscape(res.comment) + "\"") + "}";
}

// ── Trade action: DoOrderCancel ───────────────────────────────────

string DoOrderCancel(string id, ulong ticket) {
    MqlTradeRequest req = {};
    MqlTradeResult  res = {};

    req.action = TRADE_ACTION_REMOVE;
    req.order  = ticket;

    if(!OrderSend(req, res)) {
        int err = GetLastError();
        return "{\"id\":\"" + id + "\",\"success\":false,"
               "\"data\":{},\"error\":\"OrderDelete failed, error=" + IntegerToString(err) + "\"}";
    }

    return "{\"id\":\"" + id + "\",\"success\":" + (res.retcode == TRADE_RETCODE_DONE ? "true" : "false") + ","
           "\"data\":{\"retcode\":" + IntegerToString(res.retcode) + "},"
           "\"error\":" + (res.retcode == TRADE_RETCODE_DONE ? "null" : "\"" + _JsonEscape(res.comment) + "\"") + "}";
}

// ── Trade action: DoOrderModify ───────────────────────────────────

string DoOrderModify(string id, ulong ticket, double sl, double tp) {
    if(!PositionSelectByTicket(ticket)) {
        return "{\"id\":\"" + id + "\",\"success\":false,"
               "\"data\":{},\"error\":\"Position not found: " + IntegerToString(ticket) + "\"}";
    }

    string symbol = PositionGetString(POSITION_SYMBOL);

    MqlTradeRequest req = {};
    MqlTradeResult  res = {};

    req.action   = TRADE_ACTION_SLTP;
    req.symbol   = symbol;
    req.position = ticket;
    req.sl       = (sl > 0) ? sl : PositionGetDouble(POSITION_SL);
    req.tp       = (tp > 0) ? tp : PositionGetDouble(POSITION_TP);

    if(!OrderSend(req, res)) {
        int err = GetLastError();
        return "{\"id\":\"" + id + "\",\"success\":false,"
               "\"data\":{},\"error\":\"OrderSend SLTP failed, error=" + IntegerToString(err) + "\"}";
    }

    return "{\"id\":\"" + id + "\",\"success\":" + (res.retcode == TRADE_RETCODE_DONE ? "true" : "false") + ","
           "\"data\":{\"retcode\":" + IntegerToString(res.retcode) + "},"
           "\"error\":" + (res.retcode == TRADE_RETCODE_DONE ? "null" : "\"" + _JsonEscape(res.comment) + "\"") + "}";
}

// ── Trade action: DoHistoryDealsGet ───────────────────────────────

string DoHistoryDealsGet(string id, long from_ts, long to_ts) {
    datetime from_dt = (datetime)from_ts;
    datetime to_dt   = (datetime)to_ts;

    if(!HistorySelect(from_dt, to_dt)) {
        return "{\"id\":\"" + id + "\",\"success\":false,"
               "\"data\":{},\"error\":\"HistorySelect failed\"}";
    }

    int total = HistoryDealsTotal();
    string deals = "[";

    for(int i = 0; i < total; i++) {
        ulong deal_ticket = HistoryDealGetTicket(i);
        if(deal_ticket == 0) continue;

        // Apply filters: entry_out + magic match + time window
        if(HistoryDealGetInteger(deal_ticket, DEAL_ENTRY) != DEAL_ENTRY_OUT) continue;
        if(HistoryDealGetInteger(deal_ticket, DEAL_MAGIC) != (long)Magic) continue;

        long deal_time = HistoryDealGetInteger(deal_ticket, DEAL_TIME);
        if(deal_time < from_ts || deal_time > to_ts) continue;

        string symbol    = HistoryDealGetString(deal_ticket, DEAL_SYMBOL);
        long   deal_type = HistoryDealGetInteger(deal_ticket, DEAL_TYPE);
        double volume    = HistoryDealGetDouble(deal_ticket, DEAL_VOLUME);
        double price     = HistoryDealGetDouble(deal_ticket, DEAL_PRICE);
        double profit    = HistoryDealGetDouble(deal_ticket, DEAL_PROFIT);
        double comm      = HistoryDealGetDouble(deal_ticket, DEAL_COMMISSION);
        double swap_val  = HistoryDealGetDouble(deal_ticket, DEAL_SWAP);
        long   reason    = HistoryDealGetInteger(deal_ticket, DEAL_REASON);
        long   pos_id    = HistoryDealGetInteger(deal_ticket, DEAL_POSITION_ID);

        string direction = (deal_type == DEAL_TYPE_SELL) ? "sell" : "buy";

        if(StringLen(deals) > 1) deals += ",";
        deals += "{"
                 "\"ticket\":" + IntegerToString(deal_ticket) + ","
                 "\"symbol\":\"" + _JsonEscape(symbol) + "\","
                 "\"direction\":\"" + direction + "\","
                 "\"volume\":" + DoubleToString(volume, 2) + ","
                 "\"price\":" + DoubleToString(price, 2) + ","
                 "\"profit\":" + DoubleToString(profit + comm + swap_val, 2) + ","
                 "\"reason\":\"" + _DealReasonToString(reason) + "\","
                 "\"magic\":" + IntegerToString(Magic) + ","
                 "\"position_id\":" + IntegerToString(pos_id) + ","
                 "\"time\":" + IntegerToString(deal_time)
                 + "}";
    }

    deals += "]";

    return "{\"id\":\"" + id + "\",\"success\":true,"
           "\"data\":{\"deals\":" + deals + "},"
           "\"error\":null}";
}

// ── File I/O: WriteResult ─────────────────────────────────────────

void WriteResult(string json) {
    int f = FileOpen(RESULT_FILE, FILE_WRITE|FILE_TXT|FILE_ANSI);
    if(f == INVALID_HANDLE) return;
    FileWriteString(f, json);
    FileClose(f);
}

// ── File I/O: PushEvent ───────────────────────────────────────────

void PushEvent(string event_json) {
    int f = FileOpen(EVT_FILE, FILE_READ|FILE_WRITE|FILE_TXT|FILE_ANSI);
    if(f == INVALID_HANDLE) {
        f = FileOpen(EVT_FILE, FILE_WRITE|FILE_TXT|FILE_ANSI);
        if(f == INVALID_HANDLE) return;
    } else {
        FileSeek(f, 0, SEEK_END);
    }
    FileWriteString(f, event_json + "\n");
    FileClose(f);
}

// ── Core: PushHeartbeat ───────────────────────────────────────────

void PushHeartbeat() {
    // Account info
    long   login       = AccountInfoInteger(ACCOUNT_LOGIN);
    string server      = AccountInfoString(ACCOUNT_SERVER);
    string currency    = AccountInfoString(ACCOUNT_CURRENCY);
    double balance     = AccountInfoDouble(ACCOUNT_BALANCE);
    double equity      = AccountInfoDouble(ACCOUNT_EQUITY);
    double margin      = AccountInfoDouble(ACCOUNT_MARGIN);
    double free_margin = AccountInfoDouble(ACCOUNT_MARGIN_FREE);

    // Positions
    string pos_json = "[";
    int pos_total = PositionsTotal();
    for(int i = 0; i < pos_total; i++) {
        ulong ticket = PositionGetTicket(i);
        if(!PositionSelectByTicket(ticket)) continue;

        string p_symbol    = PositionGetString(POSITION_SYMBOL);
        long   p_type      = PositionGetInteger(POSITION_TYPE);
        double p_volume    = PositionGetDouble(POSITION_VOLUME);
        double p_open      = PositionGetDouble(POSITION_PRICE_OPEN);
        double p_current   = PositionGetDouble(POSITION_PRICE_CURRENT);
        double p_sl        = PositionGetDouble(POSITION_SL);
        double p_tp        = PositionGetDouble(POSITION_TP);
        double p_profit    = PositionGetDouble(POSITION_PROFIT);
        long   p_magic     = PositionGetInteger(POSITION_MAGIC);
        string p_type_str  = (p_type == POSITION_TYPE_BUY) ? "buy" : "sell";

        if(StringLen(pos_json) > 1) pos_json += ",";
        pos_json += "{"
                    "\"ticket\":" + IntegerToString(ticket) + ","
                    "\"symbol\":\"" + _JsonEscape(p_symbol) + "\","
                    "\"type\":\"" + p_type_str + "\","
                    "\"volume\":" + DoubleToString(p_volume, 2) + ","
                    "\"price_open\":" + DoubleToString(p_open, 2) + ","
                    "\"price_current\":" + DoubleToString(p_current, 2) + ","
                    "\"sl\":" + DoubleToString(p_sl, 2) + ","
                    "\"tp\":" + DoubleToString(p_tp, 2) + ","
                    "\"profit\":" + DoubleToString(p_profit, 2) + ","
                    "\"magic\":" + IntegerToString(p_magic)
                    + "}";
    }
    pos_json += "]";

    // Tick
    string tick_json = "{}";
    MqlTick tick;
    string sym = _Symbol;
    if(SymbolInfoTick(sym, tick)) {
        tick_json = "{"
                    "\"symbol\":\"" + _JsonEscape(sym) + "\","
                    "\"bid\":" + DoubleToString(tick.bid, 2) + ","
                    "\"ask\":" + DoubleToString(tick.ask, 2) + ","
                    "\"last\":" + DoubleToString(tick.last, 2)
                    + "}";
    }

    string body = "{"
                  "\"ts\":" + IntegerToString((long)TimeGMT()) + ","
                  "\"account\":{"
                  "\"login\":" + IntegerToString(login) + ","
                  "\"server\":\"" + _JsonEscape(server) + "\","
                  "\"currency\":\"" + _JsonEscape(currency) + "\","
                  "\"balance\":" + DoubleToString(balance, 2) + ","
                  "\"equity\":" + DoubleToString(equity, 2) + ","
                  "\"margin\":" + DoubleToString(margin, 2) + ","
                  "\"free_margin\":" + DoubleToString(free_margin, 2)
                  + "},"
                  "\"positions\":" + pos_json + ","
                  "\"tick\":" + tick_json
                  + "}";

    int f = FileOpen(HB_FILE, FILE_WRITE|FILE_TXT|FILE_ANSI);
    if(f == INVALID_HANDLE) return;
    FileWriteString(f, body);
    FileClose(f);
}

// ── Core: PollCommand ─────────────────────────────────────────────

void PollCommand() {
    if(!FileIsExist(CMD_FILE)) return;

    int f = FileOpen(CMD_FILE, FILE_READ|FILE_TXT|FILE_SHARE_READ|FILE_ANSI);
    if(f == INVALID_HANDLE) return;

    string content = FileReadString(f, (int)FileSize(f));
    FileClose(f);
    FileDelete(CMD_FILE);

    string id     = JsonGetString(content, "id");
    string action = JsonGetString(content, "action");

    // Extract the "params" JSON object substring
    string params_str = "";
    int params_start = StringFind(content, "\"params\":");
    if(params_start >= 0) {
        params_start = StringFind(content, "{", params_start);
        if(params_start >= 0) {
            int depth = 1;
            int pos = params_start + 1;
            while(pos < StringLen(content) && depth > 0) {
                if(content[pos] == '{') depth++;
                else if(content[pos] == '}') depth--;
                pos++;
            }
            params_str = StringSubstr(content, params_start, pos - params_start);
        }
    }

    // Dispatch
    string result_json;
    if(action == "order_send") {
        string sym      = JsonGetString(params_str, "symbol");
        string type_str = JsonGetString(params_str, "type");
        double vol      = JsonGetDouble(params_str, "volume");
        double sl       = JsonGetDouble(params_str, "sl");
        double tp       = JsonGetDouble(params_str, "tp");
        ulong  mag      = (ulong)JsonGetLong(params_str, "magic");
        string cmt      = JsonGetString(params_str, "comment");
        string fill_str = JsonGetString(params_str, "filling");

        int otype = _MapOrderType(type_str);
        if(otype < 0) otype = ORDER_TYPE_BUY;
        if(sym == "") sym = _Symbol;
        if(vol <= 0) vol = 0.01;
        if(mag == 0) mag = Magic;
        if(cmt == "") cmt = "Relay";
        int filling = _MapFilling(fill_str);

        result_json = DoOrderSend(id, sym, otype, vol, sl, tp, mag, cmt, filling);
    }
    else if(action == "order_close") {
        ulong ticket = (ulong)JsonGetLong(params_str, "ticket");
        double vol   = JsonGetDouble(params_str, "volume");
        result_json = DoOrderClose(id, ticket, vol);
    }
    else if(action == "order_close_all") {
        string sym = JsonGetString(params_str, "symbol");
        string dir = JsonGetString(params_str, "direction");
        if(sym == "") sym = _Symbol;
        if(dir == "") dir = "all";
        result_json = DoOrderCloseAll(id, sym, dir);
    }
    else if(action == "order_pending") {
        string sym      = JsonGetString(params_str, "symbol");
        string type_str = JsonGetString(params_str, "type");
        double price_val = JsonGetDouble(params_str, "price");
        double vol      = JsonGetDouble(params_str, "volume");
        double sl       = JsonGetDouble(params_str, "sl");
        double tp       = JsonGetDouble(params_str, "tp");
        ulong  mag      = (ulong)JsonGetLong(params_str, "magic");

        int otype = _MapPendingType(type_str);
        if(otype < 0) otype = ORDER_TYPE_BUY_LIMIT;
        if(sym == "") sym = _Symbol;
        if(vol <= 0) vol = 0.01;
        if(mag == 0) mag = Magic;

        result_json = DoOrderPending(id, sym, otype, price_val, vol, sl, tp, mag);
    }
    else if(action == "order_cancel") {
        ulong ticket = (ulong)JsonGetLong(params_str, "ticket");
        result_json = DoOrderCancel(id, ticket);
    }
    else if(action == "order_get_pending") {
        ulong ticket = (ulong)JsonGetLong(params_str, "ticket");
        bool exists = false;
        if(OrderSelect(ticket)) {
            exists = true;
        }
        result_json = "{\"id\":\"" + id + "\",\"success\":true,"
                      "\"data\":{\"exists\":" + (exists ? "true" : "false") + "},"
                      "\"error\":null}";
    }
    else if(action == "order_modify") {
        ulong ticket = (ulong)JsonGetLong(params_str, "ticket");
        double sl    = JsonGetDouble(params_str, "sl");
        double tp    = JsonGetDouble(params_str, "tp");
        result_json = DoOrderModify(id, ticket, sl, tp);
    }
    else if(action == "history_deals_get") {
        long from_ts = JsonGetLong(params_str, "from_ts");
        long to_ts   = JsonGetLong(params_str, "to_ts");
        result_json = DoHistoryDealsGet(id, from_ts, to_ts);
    }
    else {
        result_json = "{\"id\":\"" + id + "\",\"success\":false,\"data\":{},\"error\":\"Unknown action\"}";
    }

    WriteResult(result_json);
}

// ── Core: PushDeals ───────────────────────────────────────────────

void PushDeals() {
    datetime now = TimeCurrent();
    // Select history from last known trade + 1 second, up to now
    datetime from_dt = g_last_trade_ts + 1;
    if(from_dt <= 0) from_dt = now - 3600;  // first run: look back 1 hour max

    if(!HistorySelect(from_dt, now)) return;

    int total   = HistoryDealsTotal();
    datetime max_ts = g_last_trade_ts;

    for(int i = 0; i < total; i++) {
        ulong deal_ticket = HistoryDealGetTicket(i);
        if(deal_ticket == 0) continue;

        if(HistoryDealGetInteger(deal_ticket, DEAL_ENTRY) != DEAL_ENTRY_OUT) continue;
        if(HistoryDealGetInteger(deal_ticket, DEAL_MAGIC) != (long)Magic) continue;

        long deal_time = HistoryDealGetInteger(deal_ticket, DEAL_TIME);
        if(deal_time <= (long)g_last_trade_ts) continue;

        string symbol    = HistoryDealGetString(deal_ticket, DEAL_SYMBOL);
        long   deal_type = HistoryDealGetInteger(deal_ticket, DEAL_TYPE);
        double volume    = HistoryDealGetDouble(deal_ticket, DEAL_VOLUME);
        double price     = HistoryDealGetDouble(deal_ticket, DEAL_PRICE);
        double profit    = HistoryDealGetDouble(deal_ticket, DEAL_PROFIT);
        double comm      = HistoryDealGetDouble(deal_ticket, DEAL_COMMISSION);
        double swap_val  = HistoryDealGetDouble(deal_ticket, DEAL_SWAP);
        long   reason    = HistoryDealGetInteger(deal_ticket, DEAL_REASON);
        long   pos_id    = HistoryDealGetInteger(deal_ticket, DEAL_POSITION_ID);

        string direction = (deal_type == DEAL_TYPE_SELL) ? "sell" : "buy";

        string body = "{"
                      "\"event\":\"deal_closed\","
                      "\"deal\":{"
                      "\"ticket\":" + IntegerToString(deal_ticket) + ","
                      "\"symbol\":\"" + _JsonEscape(symbol) + "\","
                      "\"direction\":\"" + direction + "\","
                      "\"volume\":" + DoubleToString(volume, 2) + ","
                      "\"price\":" + DoubleToString(price, 2) + ","
                      "\"profit\":" + DoubleToString(profit + comm + swap_val, 2) + ","
                      "\"reason\":\"" + _DealReasonToString(reason) + "\","
                      "\"magic\":" + IntegerToString(Magic) + ","
                      "\"position_id\":" + IntegerToString(pos_id) + ","
                      "\"time\":" + IntegerToString(deal_time)
                      + "}}";

        PushEvent(body);

        if((datetime)deal_time > max_ts) max_ts = (datetime)deal_time;
    }

    // Set to max deal time from this batch (not TimeCurrent())
    if(max_ts > g_last_trade_ts) g_last_trade_ts = max_ts;
}

// ── EA event handlers ─────────────────────────────────────────────

int OnInit() {
    // Initialize last trade ts to now, so OnTrade doesn't replay old deals
    g_last_trade_ts = TimeCurrent();

    PushHeartbeat();
    g_last_hb_tick = GetTickCount();

    EventSetMillisecondTimer(500);

    Print("RelayBridge v4 started — heartbeat=", HeartbeatS,
          "s magic=", Magic);

    return INIT_SUCCEEDED;
}

void OnDeinit(const int reason) {
    EventKillTimer();
    Print("RelayBridge v4 stopped — reason=", reason);
}

void OnTimer() {
    PollCommand();

    uint now_tick = GetTickCount();
    if(now_tick - g_last_hb_tick >= (uint)(HeartbeatS * 1000)) {
        PushHeartbeat();
        g_last_hb_tick = now_tick;
    }
}

void OnTrade() {
    PushDeals();
}
