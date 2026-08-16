//+------------------------------------------------------------------+
//|                                                json_helper.mqh   |
//|                                    Relay Bridge JSON Helpers     |
//+------------------------------------------------------------------+
#property copyright "Relay"

string JsonGetString(string json, string key) {
    string pattern = "\"" + key + "\":";
    int pos = StringFind(json, pattern);
    if(pos < 0) return "";
    pos += StringLen(pattern);
    while(pos < StringLen(json) && json[pos] == ' ') pos++;
    if(pos >= StringLen(json) || json[pos] != '\"') return "";
    pos++;
    string result = "";
    while(pos < StringLen(json)) {
        if(json[pos] == '\\' && pos+1 < StringLen(json)) { pos += 2; continue; }
        if(json[pos] == '\"') break;
        result += CharToString((uchar)json[pos]);
        pos++;
    }
    return result;
}

long JsonGetLong(string json, string key) {
    string pattern = "\"" + key + "\":";
    int pos = StringFind(json, pattern);
    if(pos < 0) return 0;
    pos += StringLen(pattern);
    while(pos < StringLen(json) && json[pos] == ' ') pos++;
    bool is_neg = (pos < StringLen(json) && json[pos] == '-');
    if(is_neg) pos++;
    string num = "";
    while(pos < StringLen(json) && json[pos] >= '0' && json[pos] <= '9') {
        num += CharToString((uchar)json[pos]);
        pos++;
    }
    return is_neg ? -StringToInteger(num) : StringToInteger(num);
}

double JsonGetDouble(string json, string key) {
    string pattern = "\"" + key + "\":";
    int pos = StringFind(json, pattern);
    if(pos < 0) return 0.0;
    pos += StringLen(pattern);
    while(pos < StringLen(json) && json[pos] == ' ') pos++;
    bool is_neg = (pos < StringLen(json) && json[pos] == '-');
    if(is_neg) pos++;
    string num = "";
    while(pos < StringLen(json) &&
          ((json[pos] >= '0' && json[pos] <= '9') || json[pos] == '.')) {
        num += CharToString((uchar)json[pos]);
        pos++;
    }
    return is_neg ? -StringToDouble(num) : StringToDouble(num);
}

bool JsonGetBool(string json, string key) {
    string pattern = "\"" + key + "\":";
    int pos = StringFind(json, pattern);
    if(pos < 0) return false;
    pos += StringLen(pattern);
    while(pos < StringLen(json) && json[pos] == ' ') pos++;
    return (pos < StringLen(json) && (json[pos] == 't' || json[pos] == 'T'));
}
