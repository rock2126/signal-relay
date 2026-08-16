//+------------------------------------------------------------------+
//|                                       RelayBridge_verify.mq5     |
//|                                       v3 HTTP Verification EA     |
//+------------------------------------------------------------------+
#property strict
#property version "1.0"
#property description "Relay v3 Verify: WebRequest GET + POST + OnTimer"

input int RelayPort = 8080;
input int TimerMs    = 200;

int OnInit() {
    EventSetMillisecondTimer(TimerMs);
    Print("=== Relay Verify: OnInit OK ===");

    string hb = "{\"ts\":" + IntegerToString((long)TimeCurrent()) +
                ",\"account\":{\"login\":0,\"server\":\"verify\",\"currency\":\"USD\"," +
                "\"balance\":0,\"equity\":0,\"margin\":0,\"free_margin\":0}," +
                "\"positions\":[],\"tick\":{}}";

    char req[];
    char resp[];
    string resultHeaders;

    StringToCharArray(hb, req, 0, WHOLE_ARRAY, CP_UTF8);

    string url = "http://127.0.0.1:" + IntegerToString(RelayPort) + "/internal/mt5_heartbeat";
    int r = WebRequest("POST", url, "Content-Type: application/json\r\n", 2000, req, resp, resultHeaders);
    Print("POST /internal/mt5_heartbeat -> HTTP ", r, " (200=pass)");
    return(INIT_SUCCEEDED);
}

void OnDeinit(const int reason) {
    EventKillTimer();
}

void OnTimer() {
    char req[];
    char resp[];
    string resultHeaders;

    string url = "http://127.0.0.1:" + IntegerToString(RelayPort) + "/internal/mt5_cmd";
    int r = WebRequest("GET", url, "Accept: application/json\r\n", 1000, req, resp, resultHeaders);
    string body = CharArrayToString(resp, 0, WHOLE_ARRAY, CP_UTF8);
    Print("GET /internal/mt5_cmd -> HTTP ", r, " body: ", body);
    EventKillTimer();
}

void OnTrade() {}
