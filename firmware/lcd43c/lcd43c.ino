// CoScene terminal for the Waveshare ESP32-S3-Touch-LCD-4.3C (800x480).
//
// Four screens, light theme:
//   Home    - mesh status, face query (built-in portrait), "Shared photos", "Voice search"
//   Gallery - one photo at a time; swipe or < > to step, tap a face to find that person
//   Results - text/face hits as a thumbnail grid (tap one to open it), or a clear "No match"
//   Voice   - hold to talk, the transcript is searched on the mesh
//
// All AI stays on the Python nodes; this board only speaks HTTP and draws.
// Network and JPEG work never runs inside an LVGL event: callbacks only queue an action
// and show a status line, loop() does the work, so the screen never freezes.

#include <WiFi.h>
#include <ESPmDNS.h>
#include <HTTPClient.h>
#include <ArduinoJson.h>

#if __has_include("secrets.h")
#include "secrets.h"
#else
#error "Copy secrets.example.h to secrets.h and fill in your Wi-Fi"
#endif

#include "src/lvgl_port/lvgl_port.h"
#include <JPEGDEC.h>
#include "esp32-hal-psram.h"
#include <WiFiClientSecure.h>
#include <WebServer.h>
#include "src/speaker_microphone/codec_dev.h"
#include "personal_reference.h"
#include "SD_MMC.h"
#include <CoSceneNode.h>

// JPEGDEC keeps several KB of state in the object and the decode runs on the Arduino
// loop task; the default 8KB stack is not enough.
SET_LOOP_TASK_STACK_SIZE(16 * 1024);

// ------------------------------------------------------------------ palette
#define C_BG        lv_color_hex(0xF5F7FA)
#define C_CARD      lv_color_hex(0xFFFFFF)
#define C_INK       lv_color_hex(0x1B2430)
#define C_MUTED     lv_color_hex(0x6B7A8F)
#define C_TEAL      lv_color_hex(0x0E9F8E)
#define C_CORAL     lv_color_hex(0xE4685C)
#define C_PILL      lv_color_hex(0xDFF3EE)
#define C_LINE      lv_color_hex(0xE2E8F0)

// ------------------------------------------------------------------ screens
enum { SCR_HOME, SCR_RESULTS, SCR_GALLERY, SCR_VOICE, SCR_COUNT };
static lv_obj_t *g_scr[SCR_COUNT];
static int g_cur = SCR_HOME;

static lv_obj_t *lbl_mesh   = nullptr;
static lv_obj_t *lbl_bat    = nullptr;
static lv_obj_t *lbl_sd     = nullptr;      // TF card status: indexing progress / removed
static lv_obj_t *lbl_result = nullptr;
static lv_obj_t *grid       = nullptr;      // container holding result thumbnails

static lv_obj_t *gal_img    = nullptr;
static lv_obj_t *gal_count  = nullptr;
static lv_obj_t *gal_title  = nullptr;
static lv_obj_t *lbl_voice  = nullptr;
static lv_obj_t *btn_talk   = nullptr;
static lv_obj_t *lbl_vstate = nullptr;      // voice status (English, Montserrat)

// ------------------------------------------------------------------ state
static String   g_nodeUrl;
static String   g_nodeId;
static WebServer photoServer(8765);
static char     g_pending[96] = {0};   // a question (UTF-8, up to ~30 Chinese characters)
static volatile bool g_pendingSet = false;

enum Action { ACT_NONE, ACT_SHARED, ACT_SELFIE, ACT_GAL_STEP, ACT_GAL_FACE, ACT_OPEN_RESULT };
static volatile Action g_action = ACT_NONE;
static volatile int    g_actionArg = 0;          // step (+1/-1) or result index
static volatile int    g_tapX = -1, g_tapY = -1; // gallery tap, 1/10000 of the image
static volatile bool   g_working = false;        // an action is running in loop()
static uint32_t g_lastPoll = 0;

// Preset questions go through the node's OCR+BGE text search (q=), like voice. The text model
// is Chinese, so the question is asked in Chinese; the button shows ASCII (Montserrat font).
static const char *KEYWORDS[] = {"考试安排", "梯度下降", "注意力机制", "Transformer"};
static const char *LABELS[]   = {"exam", "gradient", "attention", "Transformer"};
static const int   N_KEYWORDS = sizeof(KEYWORDS) / sizeof(KEYWORDS[0]);

// gallery: photo ids of the node we are browsing, and the index on screen
#define MAX_GALLERY 64
static int  g_galIds[MAX_GALLERY];
static String g_galNode[MAX_GALLERY];   // node URL that owns each photo
static String g_galNodeId[MAX_GALLERY]; // node id, used for face_node queries
static String g_galName[MAX_GALLERY];   // device name shown under the photo
static int  g_galCount = 0;
static int  g_galIndex = 0;
// last result list, so tapping a thumbnail opens it in the gallery
#define MAX_RESULTS 20
static int    g_resIds[MAX_RESULTS];
static String g_resNode[MAX_RESULTS], g_resNodeId[MAX_RESULTS], g_resName[MAX_RESULTS];
static int    g_resCount = 0;

// voice: 44.1k stereo 16-bit, as the codec is configured; downmixed to mono for ASR
#define REC_RATE     44100
#define REC_CH       2
#define REC_SECONDS  8
#define ASR_RATE     16000   // uploaded rate: plenty for speech, 2.75x less than 44.1 kHz over TLS
#define REC_TAIL_MS  300   // keep capturing briefly after release, or the last syllable is cut
static int16_t *g_recBuf = nullptr;
static size_t   g_recCap = 0;
static size_t   g_recBytes = 0;
static volatile bool g_voiceDown = false;   // finger on the button
static volatile bool g_voiceGo   = false;   // pipeline requested
static volatile bool g_voiceBusy = false;

// ------------------------------------------------------------------ thumbnails
#define MAX_THUMBS 6

struct Thumb {
    lv_obj_t    *img = nullptr;
    uint16_t    *px  = nullptr;
    lv_img_dsc_t dsc = {};
};
static Thumb g_thumbs[MAX_THUMBS];

struct DecCtx { uint16_t *buf; int stride; int rows; int maxX; int maxY; };

static int jpeg_draw(JPEGDRAW *p) {
    DecCtx *c = (DecCtx *)p->pUser;
    for (int row = 0; row < p->iHeight; row++) {
        int y = p->y + row;
        if (y < 0 || y >= c->rows) continue;
        int x = p->x, n = p->iWidth, skip = 0;
        if (x < 0) { skip = -x; n += x; x = 0; }
        if (x + n > c->stride) n = c->stride - x;
        if (n <= 0) continue;
        memcpy(c->buf + (size_t)y * c->stride + x,
               p->pPixels + (size_t)row * p->iWidth + skip, (size_t)n * 2);
    }
    if (p->x + p->iWidth  > c->maxX) c->maxX = p->x + p->iWidth;
    if (p->y + p->iHeight > c->maxY) c->maxY = p->y + p->iHeight;
    return 1;
}

static String self_url(void) { return "http://" + WiFi.localIP().toString() + ":8765"; }

// A photo on this board (embedded portrait or TF card) is read directly, not over HTTP.
static uint8_t *local_photo_bytes(const String &url, size_t *outLen) {
    String base = self_url();
    if (!url.startsWith(base + "/api/thumb/") && !url.startsWith(base + "/api/photo/")) return nullptr;
    size_t n = 0;
    uint8_t *b = coscene::readOwnPhoto(url.substring(base.length() + 11).toInt(), n);
    *outLen = n;
    return b;
}

static uint8_t *http_get_bytes(const String &url, size_t *outLen) {
    if (uint8_t *local = local_photo_bytes(url, outLen)) return local;
    HTTPClient http;
    http.setTimeout(8000);
    if (!http.begin(url)) return nullptr;
    int code = http.GET();
    if (code != 200) { http.end(); return nullptr; }
    int n = http.getSize();
    if (n <= 0 || n > 600000) { http.end(); return nullptr; }
    uint8_t *buf = (uint8_t *)ps_malloc(n);
    if (!buf) { http.end(); return nullptr; }
    WiFiClient *s = http.getStreamPtr();
    int got = 0;
    uint32_t t0 = millis();
    while (got < n && millis() - t0 < 12000) {
        int r = s->readBytes(buf + got, n - got);
        if (r > 0) { got += r; t0 = millis(); } else delay(5);
    }
    http.end();
    if (got != n) { free(buf); return nullptr; }
    *outLen = (size_t)n;
    return buf;
}

// Decode a JPEG to RGB565. The real output size comes from the draw callback instead of
// trusting JPEGDEC's rounding, then rows are compacted so LVGL can take the buffer as-is.
static bool decode_jpeg(uint8_t *jpg, size_t len, int scale, uint16_t **outPx, int *outW, int *outH) {
    static JPEGDEC jpeg;
    if (!jpeg.openRAM(jpg, len, jpeg_draw)) return false;
    jpeg.setPixelType(RGB565_LITTLE_ENDIAN);
    int div = (scale == JPEG_SCALE_HALF) ? 2 : (scale == JPEG_SCALE_EIGHTH ? 8 : 4);
    int sw = jpeg.getWidth() / div + 8;
    int sh = jpeg.getHeight() / div + 8;
    uint16_t *scratch = (uint16_t *)ps_malloc((size_t)sw * sh * 2);
    if (!scratch) { jpeg.close(); return false; }
    DecCtx ctx{scratch, sw, sh, 0, 0};
    jpeg.setUserPointer(&ctx);
    int ok = jpeg.decode(0, 0, scale);
    jpeg.close();
    if (!ok || ctx.maxX <= 0 || ctx.maxY <= 0 || ctx.maxX > sw || ctx.maxY > sh) {
        free(scratch);
        return false;
    }
    int tw = ctx.maxX, th = ctx.maxY;
    uint16_t *px = (uint16_t *)ps_malloc((size_t)tw * th * 2);
    if (!px) { free(scratch); return false; }
    for (int y = 0; y < th; y++) memcpy(px + (size_t)y * tw, scratch + (size_t)y * sw, (size_t)tw * 2);
    free(scratch);
    *outPx = px; *outW = tw; *outH = th;
    return true;
}

// ------------------------------------------------------------------ ui helpers
static void ui_text(lv_obj_t *lbl, const String &text) {
    if (!lbl) return;
    if (lvgl_port_lock(-1)) {
        lv_label_set_text(lbl, text.c_str());
        lvgl_port_unlock();
    }
}

static void go(int screen) {
    if (screen < 0 || screen >= SCR_COUNT) return;
    g_cur = screen;
    if (lvgl_port_lock(-1)) { lv_scr_load(g_scr[screen]); lvgl_port_unlock(); }
}

static void clear_thumbs(void) {
    if (!lvgl_port_lock(-1)) return;
    for (int i = 0; i < MAX_THUMBS; i++) {
        if (g_thumbs[i].img) { lv_obj_del(g_thumbs[i].img); g_thumbs[i].img = nullptr; }
        if (g_thumbs[i].px)  { free(g_thumbs[i].px);      g_thumbs[i].px  = nullptr; }
    }
    lvgl_port_unlock();
}

// ------------------------------------------------------------------ network
static uint16_t bat_raw_avg(int n) {
    uint32_t acc = 0;
    for (int i = 0; i < n; i++) { acc += IO_EXTENSION_Adc_Input(); delay(10); }
    return (uint16_t)(acc / n);
}

static float raw_to_volts(uint16_t raw) { return raw * 3.0f * 3.3f / 1023.0f; }

static int volts_to_pct(float v) {
    static const float vs[] = {4.20f, 4.10f, 4.00f, 3.90f, 3.80f, 3.70f, 3.60f, 3.50f, 3.40f, 3.30f, 3.20f, 3.00f};
    static const int   ps[] = {100,    90,    78,    65,    52,    40,    30,    20,    12,     6,     2,     0};
    const int n = sizeof(vs) / sizeof(vs[0]);
    if (v >= vs[0]) return 100;
    if (v <= vs[n - 1]) return 0;
    for (int i = 0; i < n - 1; i++) {
        if (v <= vs[i] && v >= vs[i + 1]) {
            float f = (v - vs[i + 1]) / (vs[i] - vs[i + 1]);
            return ps[i + 1] + (int)(f * (ps[i] - ps[i + 1]));
        }
    }
    return 0;
}

static void battery_update(void) {
    float v = raw_to_volts(bat_raw_avg(12));
    char buf[32];
    snprintf(buf, sizeof(buf), "%.2fV  %d%%", v, volts_to_pct(v));
    ui_text(lbl_bat, buf);
    Serial.printf("[bat] %.2fV pct=%d\n", v, volts_to_pct(v));
}

static void scan_diag(void) {
    Serial.println("[scan] scanning ...");
    int n = WiFi.scanNetworks(false, true);
    for (int i = 0; i < n && i < 25; i++) {
        int ch = WiFi.channel(i);
        Serial.printf("[scan] %-24s ch=%2d (%s) rssi=%3d auth=%d%s\n",
                      WiFi.SSID(i).c_str(), ch, ch <= 14 ? "2.4G" : "5G",
                      WiFi.RSSI(i), (int)WiFi.encryptionType(i),
                      WiFi.SSID(i) == WIFI_SSID ? "  <-- target" : "");
    }
    WiFi.scanDelete();
}

static bool wifi_connect(uint32_t timeout_ms) {
    WiFi.mode(WIFI_STA);
    Serial.printf("[net] connecting to \"%s\" ...\n", WIFI_SSID);
    WiFi.begin(WIFI_SSID, WIFI_PASS);
    uint32_t t0 = millis();
    while (WiFi.status() != WL_CONNECTED && millis() - t0 < timeout_ms) delay(200);
    if (WiFi.status() != WL_CONNECTED) {
        Serial.printf("[net] Wi-Fi FAILED, status=%d\n", (int)WiFi.status());
        scan_diag();
        return false;
    }
    Serial.printf("[net] Wi-Fi ok, ip=%s rssi=%d\n", WiFi.localIP().toString().c_str(), WiFi.RSSI());
    return true;
}

// Score a candidate by its OWN indexed photos, not the mesh total. A coordinator-only
// node can see 38 photos from its peers, but /api/thumb/{id} for those lives elsewhere.
static int node_score(const String &base) {
    HTTPClient http;
    http.setTimeout(3000);
    if (!http.begin(base + "/api/mesh")) return -1;
    int code = http.GET();
    if (code != 200) {
        Serial.printf("[net] %s/api/mesh -> %d, skipping\n", base.c_str(), code);
        http.end();
        return -1;
    }
    JsonDocument filter;
    filter["nodes"][0]["self"] = true;
    filter["nodes"][0]["url"] = true;
    filter["nodes"][0]["models"]["text"] = true;
    filter["nodes"][0]["stats"]["indexed"] = true;
    filter["nodes"][0]["llm"] = true;
    filter["nodes"][0]["power"] = true;
    JsonDocument doc;
    DeserializationError err = deserializeJson(doc, http.getStream(), DeserializationOption::Filter(filter));
    http.end();
    if (err) return -1;
    int own = 0, peers = 0, llm = 0;
    float power = 0;
    bool selfText = false;
    for (JsonObject n : doc["nodes"].as<JsonArray>()) {
        int indexed = n["stats"]["indexed"] | 0;
        const char *url = n["url"] | "";
        bool isSelf = (n["self"] | false) || (url && !url[0]);
        if (isSelf) {
            own = indexed;
            power = n["power"] | 0.0f;
            const char *t = n["models"]["text"] | "";
            selfText = t && t[0] && strcmp(t, "off") != 0;
        } else {
            peers += indexed;
        }
        if (n["llm"] | false) llm++;
    }
    // The strongest node embeds questions and faces fastest (GPU PC over Jetson); boards
    // (power 0.1) cannot embed at all.
    if (power < 1.0f) return -1;
    return (int)(power * 1000) + own * 10 + (selfText ? 5 : 0) + (llm > 0 ? 1 : 0);
}

static bool find_node(void) {
    if (!MDNS.begin("coscene-lcd43c")) Serial.println("[net] mDNS start failed");
    int n = MDNS.queryService("coscene", "tcp");
    Serial.printf("[net] mDNS found %d node(s)\n", n);
    int best = -1;
    String bestUrl, bestName;
    for (int i = 0; i < n; i++) {
        IPAddress ip = MDNS.address(i);
        if (ip == IPAddress(0, 0, 0, 0)) continue;
        if (ip == WiFi.localIP()) {
            Serial.printf("[net] skipping self at %s\n", ip.toString().c_str());
            continue;
        }
        String cand = "http://" + ip.toString() + ":" + String(MDNS.port(i));
        int score = node_score(cand);
        Serial.printf("[net] candidate %s (%s) score=%d\n",
                      cand.c_str(), MDNS.hostname(i).c_str(), score);
        if (score > best) {
            best = score;
            bestUrl = cand;
            bestName = MDNS.hostname(i);
        }
    }
    if (best >= 0) {
        g_nodeUrl = bestUrl;
        Serial.printf("[net] using %s (%s), indexed score=%d\n",
                      g_nodeUrl.c_str(), bestName.c_str(), best);
        return true;
    }
    if (strlen(NODE_URL)) {
        g_nodeUrl = NODE_URL;
        Serial.printf("[net] node from NODE_URL=%s\n", g_nodeUrl.c_str());
        return true;
    }
    return false;
}

static int g_pollFail = 0;

static bool poll_mesh(void) {
    if (g_nodeUrl.isEmpty()) return false;
    HTTPClient http;
    http.setTimeout(6000);
    if (!http.begin(g_nodeUrl + "/api/mesh")) return false;
    int code = http.GET();
    if (code != 200) {
        Serial.printf("[net] /api/mesh -> %d (%d in a row)\n", code, g_pollFail + 1);
        http.end();
        if (++g_pollFail >= 3) { g_pollFail = 0; g_nodeUrl = ""; Serial.println("[net] node lost, re-discovering"); }
        return false;
    }
    g_pollFail = 0;
    JsonDocument filter;
    filter["nodes"][0]["name"] = true;
    filter["nodes"][0]["online"] = true;
    filter["nodes"][0]["stats"]["photos"] = true;
    filter["nodes"][0]["stats"]["indexed"] = true;
    JsonDocument doc;
    DeserializationError err = deserializeJson(doc, http.getStream(), DeserializationOption::Filter(filter));
    http.end();
    if (err) return false;
    int total = 0, online = 0, indexed = 0;
    for (JsonObject n : doc["nodes"].as<JsonArray>()) {
        total++;
        if (n["online"] | false) online++;
        indexed += n["stats"]["indexed"] | 0;
    }
    bool ok = online > 0;
    Serial.printf("[mesh] %d/%d online, %d photo(s) indexed\n", online, total, indexed);
    char buf[80];
    snprintf(buf, sizeof(buf), "%s  %d/%d nodes  %d photos",
             ok ? "CONNECTED TO MESH" : "NODE OFFLINE", online, total, indexed);
    ui_text(lbl_mesh, buf);
    g_lastPoll = millis();
    return true;
}

static String photo_caption(const String &base, int pid) {
    HTTPClient http;
    http.setTimeout(4000);
    if (!http.begin(base + "/api/photo/" + String(pid) + "/meta")) return "";
    int code = http.GET();
    if (code != 200) { http.end(); return ""; }
    JsonDocument doc;
    DeserializationError err = deserializeJson(doc, http.getStream());
    http.end();
    if (err) return "";
    String cap = doc["caption"] | "";
    if (!cap.length()) cap = doc["name"] | "";
    return cap;
}

// ------------------------------------------------------------------ screens
// Home layout (800 x 480): 32 px margins, a header row, a status row, three equal cards
// and a row of one-tap questions. Every container has zero padding so positions are exact.
#define HOME_M      32
#define HOME_GAP    16
#define CARD_W      ((800 - 2 * HOME_M - 2 * HOME_GAP) / 3)   // 234
#define CARD_H      232
#define CARD_Y      130

static lv_obj_t *box(lv_obj_t *parent, int x, int y, int w, int h, lv_color_t bg, int radius) {
    lv_obj_t *o = lv_obj_create(parent);
    lv_obj_set_pos(o, x, y);
    lv_obj_set_size(o, w, h);
    lv_obj_set_style_pad_all(o, 0, 0);
    lv_obj_set_style_bg_color(o, bg, 0);
    lv_obj_set_style_bg_opa(o, LV_OPA_COVER, 0);
    lv_obj_set_style_radius(o, radius, 0);
    lv_obj_set_style_border_width(o, 0, 0);
    lv_obj_clear_flag(o, LV_OBJ_FLAG_SCROLLABLE);
    return o;
}

static lv_obj_t *text(lv_obj_t *parent, const char *s, const lv_font_t *font, lv_color_t color) {
    lv_obj_t *l = lv_label_create(parent);
    lv_obj_set_style_text_font(l, font, 0);
    lv_obj_set_style_text_color(l, color, 0);
    lv_label_set_text(l, s);
    return l;
}

// One home card: the whole card is the button; a darker press state gives feedback.
static lv_obj_t *card(lv_obj_t *parent, int x, lv_color_t tint, const char *title, const char *sub,
                      const char *cta, lv_event_cb_t cb) {
    lv_obj_t *c = box(parent, x, CARD_Y, CARD_W, CARD_H, tint, 20);
    lv_obj_set_style_shadow_width(c, 16, 0);
    lv_obj_set_style_shadow_opa(c, 24, 0);
    lv_obj_set_style_shadow_color(c, C_INK, 0);
    lv_obj_set_style_bg_color(c, lv_color_darken(tint, 40), LV_STATE_PRESSED);
    lv_obj_add_flag(c, LV_OBJ_FLAG_CLICKABLE);
    lv_obj_add_event_cb(c, cb, LV_EVENT_CLICKED, NULL);

    lv_obj_t *t = text(c, title, &lv_font_montserrat_20, lv_color_hex(0xFFFFFF));
    lv_obj_align(t, LV_ALIGN_BOTTOM_LEFT, 20, -66);
    lv_obj_t *s = text(c, sub, &lv_font_montserrat_14, lv_color_hex(0xF0F7F6));
    lv_obj_align(s, LV_ALIGN_BOTTOM_LEFT, 20, -44);
    lv_obj_t *a = text(c, cta, &lv_font_montserrat_12, lv_color_hex(0xFFFFFF));
    lv_obj_set_style_text_opa(a, LV_OPA_80, 0);
    lv_obj_align(a, LV_ALIGN_BOTTOM_LEFT, 20, -18);
    return c;
}

// Microphone drawn from shapes (the font has no mic): capsule, pickup arc, stem, base.
// cx/top position the capsule; k scales it (1 = card icon, 2 = the voice button).
static void mic_glyph(lv_obj_t *parent, int cx, int top, int k) {
    lv_color_t w = lv_color_hex(0xFFFFFF);
    lv_obj_t *cap = box(parent, cx - 15 * k, top, 30 * k, 48 * k, w, 15 * k);
    lv_obj_t *arc = lv_arc_create(parent);
    lv_obj_set_size(arc, 46 * k, 46 * k);
    lv_obj_set_pos(arc, cx - 23 * k, top + 16 * k);
    lv_arc_set_bg_angles(arc, 0, 180);
    lv_arc_set_value(arc, 0);
    lv_obj_set_style_arc_color(arc, w, LV_PART_MAIN);
    lv_obj_set_style_arc_width(arc, 4 * k, LV_PART_MAIN);
    lv_obj_set_style_arc_opa(arc, LV_OPA_0, LV_PART_INDICATOR);
    lv_obj_remove_style(arc, NULL, LV_PART_KNOB);
    lv_obj_t *stem = box(parent, cx - 2 * k, top + 56 * k, 4 * k, 14 * k, w, 2 * k);
    lv_obj_t *base = box(parent, cx - 15 * k, top + 70 * k, 30 * k, 4 * k, w, 2 * k);
    for (lv_obj_t *o : {cap, arc, stem, base}) {
        lv_obj_set_style_bg_opa(o, o == arc ? LV_OPA_0 : LV_OPA_90, 0);
        lv_obj_clear_flag(o, LV_OBJ_FLAG_CLICKABLE);
    }
}

static void on_back_home(lv_event_t *e);

// Back button + title, identical on every inner screen.
static lv_obj_t *screen_header(lv_obj_t *s, const char *title) {
    lv_obj_t *back = box(s, HOME_M, 22, 104, 44, C_CARD, 22);
    lv_obj_set_style_border_width(back, 1, 0);
    lv_obj_set_style_border_color(back, C_LINE, 0);
    lv_obj_set_style_bg_color(back, C_PILL, LV_STATE_PRESSED);
    lv_obj_add_flag(back, LV_OBJ_FLAG_CLICKABLE);
    lv_obj_add_event_cb(back, on_back_home, LV_EVENT_CLICKED, NULL);
    lv_obj_center(text(back, LV_SYMBOL_LEFT "  Back", &lv_font_montserrat_14, C_INK));
    lv_obj_t *t = text(s, title, &lv_font_montserrat_28, C_INK);
    lv_obj_set_pos(t, HOME_M + 124, 26);
    return t;
}

// Big symbol in the top-left of a card, for the cards without a photo.
static void card_icon(lv_obj_t *c, const char *symbol) {
    lv_obj_t *i = text(c, symbol, &lv_font_montserrat_44, lv_color_hex(0xFFFFFF));
    lv_obj_set_style_text_opa(i, LV_OPA_90, 0);
    lv_obj_align(i, LV_ALIGN_TOP_LEFT, 20, 20);
}

static void on_face_query(lv_event_t *e);
static void on_shared_photos(lv_event_t *e);
static void on_voice(lv_event_t *e);
static void on_keyword(lv_event_t *e);
static void on_gal_prev(lv_event_t *e);
static void on_gal_next(lv_event_t *e);
static void on_back_home(lv_event_t *e);
static void on_gallery_face(lv_event_t *e);
static void on_gallery_swipe(lv_event_t *e);
static void on_result_thumb(lv_event_t *e);
static void show_results(JsonArray results, const char *kw);

static void build_home(void) {
    lv_obj_t *s = lv_obj_create(NULL);
    lv_obj_set_style_bg_color(s, C_BG, 0);
    lv_obj_set_style_bg_opa(s, LV_OPA_COVER, 0);
    lv_obj_set_style_pad_all(s, 0, 0);
    lv_obj_clear_flag(s, LV_OBJ_FLAG_SCROLLABLE);
    g_scr[SCR_HOME] = s;

    // header: wordmark + tagline left, battery right
    lv_obj_t *title = text(s, "CoScene", &lv_font_montserrat_28, C_INK);
    lv_obj_set_pos(title, HOME_M, 22);
    lv_obj_t *sub = text(s, "Photos from every device in the room", &lv_font_montserrat_14, C_MUTED);
    lv_obj_set_pos(sub, HOME_M + 150, 32);
    lbl_bat = text(s, "--", &lv_font_montserrat_14, C_MUTED);
    lv_obj_align(lbl_bat, LV_ALIGN_TOP_RIGHT, -HOME_M, 32);

    // status row: mesh pill (left) and TF card status (right)
    lv_obj_t *pill = box(s, HOME_M, 70, 380, 36, C_PILL, 18);
    lbl_mesh = text(pill, "CONNECTING ...", &lv_font_montserrat_14, lv_color_hex(0x0B7A6C));
    lv_obj_align(lbl_mesh, LV_ALIGN_LEFT_MID, 16, 0);
    lv_obj_t *sdbox = box(s, HOME_M + 380 + HOME_GAP, 70, 800 - 2 * HOME_M - 380 - HOME_GAP, 36,
                          lv_color_hex(0xEEF1F5), 18);
    lbl_sd = text(sdbox, "TF CARD: insert one with photos", &lv_font_montserrat_14, C_MUTED);
    lv_label_set_long_mode(lbl_sd, LV_LABEL_LONG_DOT);
    lv_obj_set_width(lbl_sd, 800 - 2 * HOME_M - 380 - HOME_GAP - 32);
    lv_obj_align(lbl_sd, LV_ALIGN_LEFT_MID, 16, 0);

    // three equal cards
    // "Find me": the built-in portrait is the query; it is not shown here, the card just searches.
    lv_obj_t *me = card(s, HOME_M, C_TEAL, "Find me", "Photos I appear in", "TAP TO SEARCH  >", on_face_query);
    lv_obj_t *head = box(me, 26, 22, 36, 36, lv_color_hex(0xFFFFFF), LV_RADIUS_CIRCLE);
    lv_obj_set_style_bg_opa(head, LV_OPA_90, 0);
    lv_obj_t *body = box(me, 14, 62, 60, 30, lv_color_hex(0xFFFFFF), 15);
    lv_obj_set_style_bg_opa(body, LV_OPA_90, 0);
    lv_obj_clear_flag(head, LV_OBJ_FLAG_CLICKABLE);
    lv_obj_clear_flag(body, LV_OBJ_FLAG_CLICKABLE);

    lv_obj_t *shared = card(s, HOME_M + CARD_W + HOME_GAP, lv_color_hex(0x3E6FD8), "Shared photos",
                            "Browse every device", "TAP TO BROWSE  >", on_shared_photos);
    card_icon(shared, LV_SYMBOL_IMAGE);
    lv_obj_t *voice = card(s, HOME_M + 2 * (CARD_W + HOME_GAP), C_CORAL, "Voice search",
                           "Say what you missed", "TAP TO START  >", on_voice);
    mic_glyph(voice, 53, 18, 1);

    // one-tap questions: the same OCR + BGE text search as voice
    lv_obj_t *ask = text(s, "Ask the room", &lv_font_montserrat_14, C_MUTED);
    lv_obj_set_pos(ask, HOME_M, CARD_Y + CARD_H + 38);
    const int chipX = HOME_M + 120, chipW = (800 - HOME_M - chipX - 3 * 12) / 4;
    for (int i = 0; i < N_KEYWORDS; i++) {
        lv_obj_t *b = box(s, chipX + i * (chipW + 12), CARD_Y + CARD_H + 26, chipW, 48, C_CARD, 24);
        lv_obj_set_style_border_width(b, 1, 0);
        lv_obj_set_style_border_color(b, C_LINE, 0);
        lv_obj_set_style_bg_color(b, C_PILL, LV_STATE_PRESSED);
        lv_obj_add_flag(b, LV_OBJ_FLAG_CLICKABLE);
        lv_obj_add_event_cb(b, on_keyword, LV_EVENT_CLICKED, (void *)KEYWORDS[i]);
        lv_obj_t *l = text(b, LABELS[i], &lv_font_montserrat_14, C_INK);
        lv_obj_center(l);
    }
}

#define TILE_W   ((800 - 2 * HOME_M - 2 * 16) / 3)    // 234
static lv_obj_t *res_title = nullptr;
static lv_obj_t *res_chips[4] = {};
#define TILE_H   112
#define TILE_ROW (TILE_H + 22 + 14)

static void build_results(void) {
    lv_obj_t *s = lv_obj_create(NULL);
    lv_obj_set_style_bg_color(s, C_BG, 0);
    lv_obj_set_style_bg_opa(s, LV_OPA_COVER, 0);
    lv_obj_set_style_pad_all(s, 0, 0);
    lv_obj_clear_flag(s, LV_OBJ_FLAG_SCROLLABLE);
    g_scr[SCR_RESULTS] = s;
    res_title = screen_header(s, "Results");

    lbl_result = lv_label_create(s);
    lv_obj_set_style_text_font(lbl_result, &lv_font_simsun_16_cjk, 0);
    lv_obj_set_style_text_color(lbl_result, C_MUTED, 0);
    lv_label_set_long_mode(lbl_result, LV_LABEL_LONG_DOT);
    lv_obj_set_width(lbl_result, 800 - 2 * HOME_M);
    lv_label_set_text(lbl_result, "");
    lv_obj_set_pos(lbl_result, HOME_M, 82);

    // the same one-tap questions as the cover
    const int chipW = (800 - 2 * HOME_M - 3 * 12) / 4;
    for (int i = 0; i < N_KEYWORDS; i++) {
        lv_obj_t *b = box(s, HOME_M + i * (chipW + 12), 108, chipW, 40, C_CARD, 20);
        res_chips[i] = b;
        lv_obj_set_style_border_width(b, 1, 0);
        lv_obj_set_style_border_color(b, C_LINE, 0);
        lv_obj_set_style_bg_color(b, C_PILL, LV_STATE_PRESSED);
        lv_obj_add_flag(b, LV_OBJ_FLAG_CLICKABLE);
        lv_obj_add_event_cb(b, on_keyword, LV_EVENT_CLICKED, (void *)KEYWORDS[i]);
        lv_obj_center(text(b, LABELS[i], &lv_font_montserrat_14, C_INK));
    }

    grid = box(s, HOME_M, 166, 800 - 2 * HOME_M, 2 * TILE_ROW, C_BG, 0);
    lv_obj_set_style_bg_opa(grid, LV_OPA_TRANSP, 0);
}

// One result: the photo centre-cropped into a fixed tile, the owning device underneath.
static lv_obj_t *result_tile(int idx, lv_img_dsc_t *d, const String &device, int resultIndex) {
    lv_obj_t *w = box(grid, (idx % 3) * (TILE_W + 16), (idx / 3) * TILE_ROW, TILE_W, TILE_H + 22, C_BG, 0);
    lv_obj_set_style_bg_opa(w, LV_OPA_TRANSP, 0);
    lv_obj_add_flag(w, LV_OBJ_FLAG_CLICKABLE);
    lv_obj_add_event_cb(w, on_result_thumb, LV_EVENT_CLICKED, (void *)(intptr_t)resultIndex);
    lv_obj_t *frame = box(w, 0, 0, TILE_W, TILE_H, lv_color_hex(0xDDE3EA), 12);
    lv_obj_set_style_clip_corner(frame, true, 0);
    lv_obj_clear_flag(frame, LV_OBJ_FLAG_CLICKABLE);
    lv_obj_t *img = lv_img_create(frame);
    lv_img_set_src(img, d);
    lv_obj_center(img);
    lv_obj_t *cap = text(w, device.length() ? device.c_str() : "device", &lv_font_montserrat_12, C_MUTED);
    lv_obj_set_pos(cap, 4, TILE_H + 4);
    return w;
}

static void build_gallery(void) {
    lv_obj_t *s = lv_obj_create(NULL);
    lv_obj_set_style_bg_color(s, C_BG, 0);
    lv_obj_set_style_bg_opa(s, LV_OPA_COVER, 0);
    lv_obj_clear_flag(s, LV_OBJ_FLAG_SCROLLABLE);
    g_scr[SCR_GALLERY] = s;

    gal_title = screen_header(s, "Shared photos");

    gal_img = lv_img_create(s);
    // REAL: the object's size includes the zoom, so a tap maps to the right face
    lv_img_set_size_mode(gal_img, LV_IMG_SIZE_MODE_REAL);
    lv_obj_align(gal_img, LV_ALIGN_CENTER, 0, 10);
    lv_obj_add_flag(gal_img, LV_OBJ_FLAG_CLICKABLE);
    lv_obj_add_event_cb(gal_img, on_gallery_face, LV_EVENT_SHORT_CLICKED, NULL);
    lv_obj_add_event_cb(s, on_gallery_swipe, LV_EVENT_GESTURE, NULL);

    lv_obj_t *hint = lv_label_create(s);
    lv_obj_set_style_text_font(hint, &lv_font_montserrat_14, 0);
    lv_obj_set_style_text_color(hint, C_MUTED, 0);
    lv_label_set_text(hint, "swipe to browse  -  tap a face to find that person");
    lv_obj_align(hint, LV_ALIGN_BOTTOM_MID, 0, -52);

    gal_count = lv_label_create(s);
    lv_obj_set_style_text_font(gal_count, &lv_font_montserrat_16, 0);
    lv_obj_set_style_text_color(gal_count, C_MUTED, 0);
    lv_label_set_text(gal_count, "");
    lv_obj_align(gal_count, LV_ALIGN_BOTTOM_MID, 0, -24);

    lv_obj_t *prev = lv_btn_create(s);
    lv_obj_set_size(prev, 90, 56);
    lv_obj_align(prev, LV_ALIGN_BOTTOM_LEFT, 90, -18);
    lv_obj_set_style_bg_color(prev, C_CARD, 0);
    lv_obj_set_style_radius(prev, 16, 0);
    lv_obj_add_event_cb(prev, on_gal_prev, LV_EVENT_CLICKED, NULL);
    lv_obj_t *pl = lv_label_create(prev);
    lv_obj_set_style_text_color(pl, C_INK, 0);
    lv_label_set_text(pl, "<");
    lv_obj_center(pl);

    lv_obj_t *next = lv_btn_create(s);
    lv_obj_set_size(next, 90, 56);
    lv_obj_align(next, LV_ALIGN_BOTTOM_RIGHT, -90, -18);
    lv_obj_set_style_bg_color(next, C_CARD, 0);
    lv_obj_set_style_radius(next, 16, 0);
    lv_obj_add_event_cb(next, on_gal_next, LV_EVENT_CLICKED, NULL);
    lv_obj_t *nl = lv_label_create(next);
    lv_obj_set_style_text_color(nl, C_INK, 0);
    lv_label_set_text(nl, ">");
    lv_obj_center(nl);
}

// ------------------------------------------------------------------ gallery logic
static void gallery_show(int index) {
    if (g_galCount == 0) {
        if (lvgl_port_lock(-1)) { lv_obj_add_flag(gal_img, LV_OBJ_FLAG_HIDDEN); lvgl_port_unlock(); }
        return;
    }
    index = (index % g_galCount + g_galCount) % g_galCount;   // wrap around
    g_galIndex = index;
    int pid = g_galIds[index];
    String base = g_galNode[index];
    if (!base.length()) base = g_nodeUrl;

    size_t len = 0;
    uint8_t *jpg = http_get_bytes(base + "/api/thumb/" + String(pid), &len);
    if (!jpg) {
        Serial.printf("[gallery] #%d fetch from %s failed\n", pid, base.c_str());
        ui_text(gal_count, "photo unavailable (device offline?)");
        return;
    }
    uint16_t *px = nullptr; int w = 0, h = 0;
    bool ok = decode_jpeg(jpg, len, JPEG_SCALE_HALF, &px, &w, &h);
    free(jpg);
    if (!ok) {
        Serial.printf("[gallery] #%d decode failed\n", pid);
        ui_text(gal_count, "cannot decode photo");
        return;
    }

    if (lvgl_port_lock(-1)) {
        static lv_img_dsc_t dsc;
        dsc.header.always_zero = 0;
        dsc.header.w = (uint32_t)w;
        dsc.header.h = (uint32_t)h;
        dsc.header.cf = LV_IMG_CF_TRUE_COLOR;
        dsc.data_size = (uint32_t)w * h * 2;
        dsc.data = (const uint8_t *)px;
        if (gal_img) {
            lv_obj_clear_flag(gal_img, LV_OBJ_FLAG_HIDDEN);
            lv_img_set_src(gal_img, &dsc);
            // scale up to roughly fill the area without exceeding it
            int zoom = 256;
            if (w * 2 <= 560 && h * 2 <= 300) zoom = 512;
            lv_img_set_zoom(gal_img, zoom);
            lv_obj_align(gal_img, LV_ALIGN_CENTER, 0, 6);
        }
        lvgl_port_unlock();
    }
    // the buffer is owned by the image, replace it on the next slide
    static uint16_t *held = nullptr;
    if (held) free(held);
    held = px;

    char buf[96];
    const char *owner = g_galName[index].length() ? g_galName[index].c_str() : "device";
    snprintf(buf, sizeof(buf), "%s  |  %d / %d", owner, index + 1, g_galCount);   // ASCII: Montserrat has no "·"
    ui_text(gal_count, buf);
    Serial.printf("[gallery] #%d %dx%d (%d/%d)\n", pid, w, h, index + 1, g_galCount);
}

static void gallery_load(bool local_only) {
    g_galCount = 0;
    g_galIndex = 0;
    if (g_nodeUrl.isEmpty()) { ui_text(gal_count, "no photo node yet"); return; }
    HTTPClient http;
    http.setTimeout(30000);   // /api/search fans out to every peer; dead peers can take ~8s
    if (!http.begin(g_nodeUrl + "/api/search")) return;
    http.addHeader("Content-Type", "application/x-www-form-urlencoded");
    String body = "keywords=&limit=64";
    int code = http.POST(body);
    if (code != 200) { http.end(); ui_text(gal_count, "search HTTP " + String(code)); return; }
    JsonDocument filter;
    filter["results"][0]["photo_id"] = true;
    filter["results"][0]["node"]["url"] = true;
    filter["results"][0]["node"]["id"] = true;
    filter["results"][0]["node"]["name"] = true;
    filter["results"][0]["node"]["self"] = true;
    JsonDocument doc;
    DeserializationError err = deserializeJson(doc, http.getStream(), DeserializationOption::Filter(filter));
    http.end();
    if (err) { ui_text(gal_count, "bad response"); return; }
    for (JsonObject r : doc["results"].as<JsonArray>()) {
        if (local_only && !(r["node"]["self"] | false)) continue;
        if (g_galCount >= MAX_GALLERY) break;
        g_galIds[g_galCount] = r["photo_id"] | 0;
        g_galNode[g_galCount] = r["node"]["url"] | "";
        g_galNodeId[g_galCount] = r["node"]["id"] | "";
        g_galName[g_galCount] = r["node"]["name"] | "";
        g_galCount++;
    }
    ui_text(gal_title, local_only ? "My photos" : "Shared photos");
    if (g_galCount == 0) {
        ui_text(gal_count, local_only ? "No photos on this device" : "No shared photos");
    }
    Serial.printf("[gallery] loaded %d %s photo(s)\n", g_galCount,
                  local_only ? "local" : "shared");
}

// ------------------------------------------------------------------ voice screen
static void on_talk_pressed(lv_event_t *e);
static void on_talk_released(lv_event_t *e);

#define MIC_IDLE  lv_color_hex(0xE4685C)
#define MIC_LIVE  lv_color_hex(0xD93A3A)

static void build_voice(void) {
    lv_obj_t *s = lv_obj_create(NULL);
    lv_obj_set_style_bg_color(s, C_BG, 0);
    lv_obj_set_style_bg_opa(s, LV_OPA_COVER, 0);
    lv_obj_set_style_pad_all(s, 0, 0);
    lv_obj_clear_flag(s, LV_OBJ_FLAG_SCROLLABLE);
    g_scr[SCR_VOICE] = s;

    screen_header(s, "Voice search");

    // left: the microphone. Hold it while speaking; it turns red while recording.
    btn_talk = lv_btn_create(s);
    lv_obj_set_size(btn_talk, 168, 168);
    lv_obj_set_pos(btn_talk, 96, 150);
    lv_obj_set_style_radius(btn_talk, LV_RADIUS_CIRCLE, 0);
    lv_obj_set_style_bg_color(btn_talk, MIC_IDLE, 0);
    lv_obj_set_style_bg_color(btn_talk, MIC_LIVE, LV_STATE_PRESSED);
    lv_obj_set_style_shadow_width(btn_talk, 30, 0);
    lv_obj_set_style_shadow_opa(btn_talk, 60, 0);
    lv_obj_set_style_shadow_color(btn_talk, MIC_IDLE, 0);
    lv_obj_set_style_transform_width(btn_talk, 8, LV_STATE_PRESSED);
    lv_obj_set_style_transform_height(btn_talk, 8, LV_STATE_PRESSED);
    lv_obj_add_event_cb(btn_talk, on_talk_pressed, LV_EVENT_PRESSED, NULL);
    lv_obj_add_event_cb(btn_talk, on_talk_released, LV_EVENT_RELEASED, NULL);
    lv_obj_add_event_cb(btn_talk, on_talk_released, LV_EVENT_PRESS_LOST, NULL);
    lv_obj_set_style_outline_width(btn_talk, 0, 0);
    lv_obj_set_style_outline_width(btn_talk, 0, LV_STATE_FOCUSED);
    lv_obj_set_style_pad_all(btn_talk, 0, 0);
    mic_glyph(btn_talk, 84, 10, 2);           // 148 px tall, centred in the 168 px button

    lv_obj_t *hold = text(s, "Hold to talk", &lv_font_montserrat_16, C_INK);
    lv_obj_align_to(hold, btn_talk, LV_ALIGN_OUT_BOTTOM_MID, 0, 22);

    // right: state + transcript
    lv_obj_t *panel = box(s, 340, 120, 800 - HOME_M - 340, 240, C_CARD, 20);
    lv_obj_set_style_border_width(panel, 1, 0);
    lv_obj_set_style_border_color(panel, C_LINE, 0);

    lbl_vstate = text(panel, "READY", &lv_font_montserrat_14, C_TEAL);
    lv_obj_set_pos(lbl_vstate, 24, 22);

    lbl_voice = lv_label_create(panel);
    lv_obj_set_width(lbl_voice, 800 - HOME_M - 340 - 48);
    lv_label_set_long_mode(lbl_voice, LV_LABEL_LONG_WRAP);
    lv_obj_set_style_text_font(lbl_voice, &lv_font_simsun_16_cjk, 0);
    lv_obj_set_style_text_color(lbl_voice, C_INK, 0);
    lv_obj_set_style_text_line_space(lbl_voice, 6, 0);
    lv_label_set_text(lbl_voice, "");
    lv_obj_set_pos(lbl_voice, 24, 56);

    lv_obj_t *tip = text(panel, "Try: \"exam schedule\" or \"gradient descent\"",
                         &lv_font_montserrat_14, C_MUTED);
    lv_obj_align(tip, LV_ALIGN_BOTTOM_LEFT, 24, -20);

    lv_obj_t *foot = text(s, "Your words are matched against the text in every device's photos",
                          &lv_font_montserrat_14, C_MUTED);
    lv_obj_align(foot, LV_ALIGN_BOTTOM_MID, 0, -28);
}

// Status line and transcript are separate: status is short English, the transcript may be Chinese.
static void voice_state(const char *state, lv_color_t color) {
    if (lvgl_port_lock(-1)) {
        lv_label_set_text(lbl_vstate, state);
        lv_obj_set_style_text_color(lbl_vstate, color, 0);
        lvgl_port_unlock();
    }
}

// ------------------------------------------------------------------ audio + ASR
static void on_talk_pressed(lv_event_t *e) {
    if (g_voiceBusy) return;
    g_voiceDown = true;
    g_voiceGo = true;
    lv_label_set_text(lbl_vstate, "LISTENING - RELEASE WHEN DONE");
    lv_obj_set_style_text_color(lbl_vstate, MIC_LIVE, 0);
    lv_label_set_text(lbl_voice, "");
    Serial.println("[voice] pressed");
}

static void on_talk_released(lv_event_t *e) {
    g_voiceDown = false;
    Serial.println("[voice] released");
}

static String url_encode(const String &s) {
    static const char *hex = "0123456789ABCDEF";
    String out;
    for (size_t i = 0; i < s.length(); i++) {
        uint8_t c = (uint8_t)s[i];
        if (isalnum(c) || c == '-' || c == '_' || c == '.' || c == '~') out += (char)c;
        else { out += '%'; out += hex[c >> 4]; out += hex[c & 0x0F]; }
    }
    return out;
}

static void wav_header(uint8_t *h, uint32_t dataLen, uint32_t rate, uint16_t ch, uint16_t bits) {
    uint32_t byteRate = rate * ch * bits / 8;
    uint16_t blockAlign = (uint16_t)(ch * bits / 8);
    uint16_t fmt = 1;
    uint32_t sub1 = 16;   // Subchunk1Size is 4 bytes; a uint16_t here corrupts the WAV header
    uint32_t chunk = 36 + dataLen;
    memcpy(h, "RIFF", 4);  memcpy(h + 4, &chunk, 4);  memcpy(h + 8, "WAVEfmt ", 8);
    memcpy(h + 16, &sub1, 4); memcpy(h + 20, &fmt, 2); memcpy(h + 22, &ch, 2);
    memcpy(h + 24, &rate, 4); memcpy(h + 28, &byteRate, 4); memcpy(h + 32, &blockAlign, 2);
    memcpy(h + 34, &bits, 2);
    memcpy(h + 36, "data", 4); memcpy(h + 40, &dataLen, 4);
}

static bool voice_record(void) {
    if (!g_recBuf || !g_recCap) return false;
    size_t total = 0;
    uint32_t t0 = millis();
    while (total < g_recCap && millis() - t0 < REC_SECONDS * 1000UL) {
        size_t want = g_recCap - total;
        if (want > 8192) want = 8192;
        size_t got = 0;
        if (mic_i2s_read((uint8_t *)g_recBuf + total, want, &got, 200) != ESP_OK) break;
        total += got;
        if (!g_voiceDown) {
            // The release event lands between I2S reads; keep the tail so "astronaut"
            // and the last Chinese syllable are not clipped.
            uint32_t tail = millis();
            while (millis() - tail < REC_TAIL_MS && total < g_recCap) {
                size_t tw = g_recCap - total;
                if (tw > 8192) tw = 8192;
                size_t tg = 0;
                if (mic_i2s_read((uint8_t *)g_recBuf + total, tw, &tg, 200) != ESP_OK) break;
                total += tg;
            }
            break;
        }
    }
    g_recBytes = total;
    Serial.printf("[voice] recorded %u bytes (%.1f s)\n", (unsigned)total,
                  total / (float)(REC_RATE * REC_CH * 2));
    return total > 0;
}

// Stereo 44.1 kHz from the codec -> mono 16 kHz for ASR (linear interpolation). The direct
// TLS upload of a 44.1 kHz recording (~700 KB for 8 s) often timed out; AMOLED, which is
// reliable, uploads 16 kHz.
static int16_t *voice_downmix(size_t *outBytes) {
    size_t frames = g_recBytes / (2 * REC_CH);
    if (frames < 2) return nullptr;
    size_t outFrames = (size_t)((uint64_t)frames * ASR_RATE / REC_RATE);
    int16_t *mono = (int16_t *)ps_malloc(outFrames * 2);
    if (!mono) return nullptr;
    for (size_t j = 0; j < outFrames; j++) {
        float src = (float)j * REC_RATE / ASR_RATE;
        size_t i = (size_t)src;
        if (i + 1 >= frames) i = frames - 2;
        float f = src - i;
        float a = ((int32_t)g_recBuf[i * 2] + g_recBuf[i * 2 + 1]) * 0.5f;
        float b = ((int32_t)g_recBuf[(i + 1) * 2] + g_recBuf[(i + 1) * 2 + 1]) * 0.5f;
        mono[j] = (int16_t)(a + (b - a) * f);
    }
    *outBytes = outFrames * 2;
    return mono;
}

static int g_asrCode = 0;   // last ASR result, shown on the voice screen when it fails

static String asr_text(const String &resp) {
    JsonDocument doc;
    if (deserializeJson(doc, resp)) return "";
    return String((const char *)(doc["text"] | ""));
}

// Speech to text. Directly to DeepSeek first (this board has PSRAM and no dependency on a
// node); only if that fails, relay the WAV through the compute node's /api/asr.
static String voice_asr(int16_t *pcm, size_t bytes) {
    String bnd = "----cosceneBoundary";
    String pre = "--" + bnd + "\r\nContent-Disposition: form-data; name=\"file\"; filename=\"speech.wav\"\r\nContent-Type: audio/wav\r\n\r\n";
    String post = "\r\n--" + bnd + "--\r\n";
    size_t total = pre.length() + 44 + bytes + post.length();
    uint8_t *body = (uint8_t *)ps_malloc(total);          // multipart body; the WAV sits inside it
    if (!body) { g_asrCode = -100; return ""; }
    memcpy(body, pre.c_str(), pre.length());
    wav_header(body + pre.length(), (uint32_t)bytes, ASR_RATE, 1, 16);
    memcpy(body + pre.length() + 44, pcm, bytes);
    memcpy(body + pre.length() + 44 + bytes, post.c_str(), post.length());

    String text;
    bool ok = false;
    {   // 1) direct to DeepSeek over TLS (scoped: the TLS session is freed before any relay)
        WiFiClientSecure client;
        client.setInsecure();             // no CA store in this build; LAN demo only
        client.setHandshakeTimeout(15);   // same budgets as the AMOLED, which is reliable
        HTTPClient http;
        http.setConnectTimeout(10000);
        http.setTimeout(60000);
        if (http.begin(client, "https://api.deepseek.com/v1/tools/asr")) {
            http.addHeader("Authorization", String("Bearer ") + DEEPSEEK_API_KEY);
            http.addHeader("Content-Type", "multipart/form-data; boundary=" + bnd);
            int code = http.POST(body, total);
            g_asrCode = code;
            Serial.printf("[voice] asr direct: HTTP %d, internal heap %u\n", code,
                          (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL));
            if (code == 200) { text = asr_text(http.getString()); ok = true; }
            http.end();
        }
    }
    // 2) only if that failed: relay through the compute node's /api/asr (plain HTTP on the LAN)
    if (!ok && !g_nodeUrl.isEmpty()) {
        HTTPClient http;
        http.setConnectTimeout(3000);
        http.setTimeout(60000);
        if (http.begin(g_nodeUrl + "/api/asr")) {
            http.addHeader("Content-Type", "audio/wav");
            int code = http.POST(body + pre.length(), 44 + bytes);
            g_asrCode = code;
            Serial.printf("[voice] asr via node %s: HTTP %d\n", g_nodeUrl.c_str(), code);
            if (code == 200) text = asr_text(http.getString());
            http.end();
        }
    }
    free(body);
    return text;
}

static String clean_query(String q) {
    q.trim();
    static const char *punct[] = {".", ",", "!", "?", ";", ":", "。", "，", "！", "？", "；", "："};
    bool changed = true;
    while (changed && q.length()) {
        changed = false;
        q.trim();
        for (const char *p : punct) {
            if (q.endsWith(p)) {
                q.remove(q.length() - strlen(p));
                changed = true;
            }
        }
    }
    return q;
}

static void do_text_search(const String &text) {
    if (g_nodeUrl.isEmpty()) return;
    String q = clean_query(text);
    if (!q.length()) {
        voice_state("NOTHING TO SEARCH", C_CORAL);
        return;
    }
    HTTPClient http;
    http.setTimeout(30000);   // the coordinator may run BGE and fan out to all peers
    if (!http.begin(g_nodeUrl + "/api/search")) return;
    http.addHeader("Content-Type", "application/x-www-form-urlencoded");
    String body = "q=" + url_encode(q) + "&limit=20";
    int code = http.POST(body);
    if (code != 200) { ui_text(lbl_result, "search HTTP " + String(code)); http.end(); return; }
    JsonDocument filter;
    filter["results"][0]["photo_id"] = true;
    filter["results"][0]["node"]["id"] = true;
    filter["results"][0]["node"]["name"] = true;
    filter["results"][0]["node"]["url"] = true;
    JsonDocument doc;
    DeserializationError err = deserializeJson(doc, http.getStream(), DeserializationOption::Filter(filter));
    http.end();
    if (err) { ui_text(lbl_result, "bad json"); return; }
    JsonArray results = doc["results"].as<JsonArray>();
    Serial.printf("[voice] text query=\"%s\" -> %d\n", q.c_str(), (int)results.size());
    show_results(results, q.c_str());
}

static void voice_pipeline(void) {
    g_voiceBusy = true;
    bool ok = voice_record();
    size_t monoBytes = 0;
    int16_t *mono = ok ? voice_downmix(&monoBytes) : nullptr;
    if (!mono || monoBytes < ASR_RATE / 2) {      // under 0.25 s
        if (mono) free(mono);
        voice_state("TOO SHORT - HOLD THE BUTTON WHILE YOU SPEAK", C_CORAL);
        g_voiceBusy = false;
        return;
    }
    voice_state("RECOGNIZING SPEECH ...", C_MUTED);
    String text = voice_asr(mono, monoBytes);
    free(mono);
    if (!text.length()) {
        String why = g_asrCode == 503 ? "NODE HAS NO DEEPSEEK KEY" : g_asrCode == -100 ? "OUT OF MEMORY" :
                     g_asrCode < 0 ? "NETWORK ERROR " + String(g_asrCode) : "SPEECH SERVICE HTTP " + String(g_asrCode);
        voice_state(why.c_str(), C_CORAL);
        g_voiceBusy = false;
        return;
    }
    ui_text(lbl_voice, text);
    voice_state("SEARCHING EVERY DEVICE ...", C_TEAL);
    Serial.printf("[voice] text=\"%s\"\n", text.c_str());
    do_text_search(text);
    g_voiceBusy = false;
}

// ------------------------------------------------------------------ callbacks
static bool queue_action(Action a, int arg = 0) {
    if (g_working || g_action != ACT_NONE || g_voiceBusy) return false;   // one thing at a time
    g_actionArg = arg;
    g_action = a;
    return true;
}

static void on_shared_photos(lv_event_t *e) {
    if (!queue_action(ACT_SHARED)) return;
    ui_text(gal_title, "Shared photos");
    ui_text(gal_count, "loading photos from all devices ...");
    if (gal_img) lv_obj_add_flag(gal_img, LV_OBJ_FLAG_HIDDEN);
    go(SCR_GALLERY);
}

static void on_voice(lv_event_t *e) {
    ui_text(lbl_voice, "");
    voice_state("READY", C_TEAL);
    go(SCR_VOICE);
}

static void on_keyword(lv_event_t *e) {
    if (g_working || g_action != ACT_NONE || g_voiceBusy || g_pendingSet) return;
    const char *kw = (const char *)lv_event_get_user_data(e);
    strncpy(g_pending, kw ? kw : "", sizeof(g_pending) - 1);
    g_pendingSet = true;
    clear_thumbs();
    ui_text(lbl_result, String("searching \"") + g_pending + "\" ...");
    go(SCR_RESULTS);
}

static void gal_step(int d) {
    if (g_galCount < 2 || !queue_action(ACT_GAL_STEP, d)) return;
    ui_text(gal_count, "loading ...");
}
static void on_gal_prev(lv_event_t *e) { gal_step(-1); }
static void on_gal_next(lv_event_t *e) { gal_step(1); }
static void on_gallery_swipe(lv_event_t *e) {
    lv_indev_t *indev = lv_indev_get_act();
    if (!indev) return;
    lv_dir_t dir = lv_indev_get_gesture_dir(indev);
    if (dir == LV_DIR_LEFT) gal_step(1);          // finger moves left -> next photo
    else if (dir == LV_DIR_RIGHT) gal_step(-1);
}
static void on_result_thumb(lv_event_t *e) {
    int i = (int)(intptr_t)lv_event_get_user_data(e);
    if (i < 0 || i >= g_resCount || !queue_action(ACT_OPEN_RESULT, i)) return;
    ui_text(gal_title, "Result");
    ui_text(gal_count, "opening ...");
    if (gal_img) lv_obj_add_flag(gal_img, LV_OBJ_FLAG_HIDDEN);
    go(SCR_GALLERY);
}
static void on_back_home(lv_event_t *e) { go(SCR_HOME); }

// ------------------------------------------------------------------ results
static void show_results(JsonArray results, const char *kw) {
    go(SCR_RESULTS);
    clear_thumbs();
    // face results: their own title and no text-question chips
    bool faces = kw && strcmp(kw, "similar faces") == 0;
    if (lvgl_port_lock(-1)) {
        lv_label_set_text(res_title, faces ? "People like me" : "Results");
        for (lv_obj_t *c : res_chips) if (c) { if (faces) lv_obj_add_flag(c, LV_OBJ_FLAG_HIDDEN); else lv_obj_clear_flag(c, LV_OBJ_FLAG_HIDDEN); }
        lvgl_port_unlock();
    }
    if (faces) kw = "";
    int n = results.size();
    String what = (kw && kw[0]) ? String("\"") + kw + "\"  " : String("");
    g_resCount = 0;
    for (JsonObject r : results) {
        if (g_resCount >= MAX_RESULTS) break;
        g_resIds[g_resCount] = r["photo_id"] | 0;
        String u = r["node"]["url"] | "";
        g_resNode[g_resCount] = u.length() ? u : g_nodeUrl;
        g_resNodeId[g_resCount] = r["node"]["id"] | "";
        g_resName[g_resCount] = r["node"]["name"] | "";
        g_resCount++;
    }
    if (n == 0) {
        ui_text(lbl_result, what + "No match");
        return;
    }
    int devices = 0;
    String names[8];
    for (JsonObject r : results) {
        String name = r["node"]["name"] | "";
        if (!name.length()) continue;
        bool seen = false;
        for (int i = 0; i < devices; i++) {
            if (names[i] == name) { seen = true; break; }
        }
        if (!seen && devices < 8) names[devices++] = name;
    }
    String summary = what + String(n) + " photo(s)";
    if (devices > 1) summary += " from " + String(devices) + " devices";
    if (n > MAX_THUMBS) summary += "  (first " + String(MAX_THUMBS) + ")";
    ui_text(lbl_result, summary);

    int idx = 0;
    int drawn = 0;
    for (int ri = 0; ri < g_resCount && drawn < MAX_THUMBS; ri++) {
        int pid = g_resIds[ri];
        String base = g_resNode[ri];
        size_t len = 0;
        uint8_t *jpg = http_get_bytes(base + "/api/thumb/" + String(pid), &len);
        if (!jpg) {
            Serial.printf("[results] thumb %d from %s failed\n", pid, base.c_str());
            continue;
        }
        uint16_t *px = nullptr; int w = 0, h = 0;
        bool ok = decode_jpeg(jpg, len, JPEG_SCALE_HALF, &px, &w, &h);
        free(jpg);
        if (!ok) continue;
        idx = drawn;   // no gaps for thumbnails that failed
        if (lvgl_port_lock(-1)) {
            lv_img_dsc_t *d = &g_thumbs[idx].dsc;
            d->header.always_zero = 0;
            d->header.w = (uint32_t)w;
            d->header.h = (uint32_t)h;
            d->header.cf = LV_IMG_CF_TRUE_COLOR;
            d->data_size = (uint32_t)w * h * 2;
            d->data = (const uint8_t *)px;
            g_thumbs[idx].img = result_tile(idx, d, g_resName[ri], ri);
            g_thumbs[idx].px = px;
            lvgl_port_unlock();
        } else {
            free(px);
            continue;
        }
        drawn++;
    }
    Serial.printf("[results] %d found, %d thumbnail(s) drawn\n", n, drawn);
}

// Face channel: upload the built-in portrait once; the coordinator runs SCRFD + ArcFace.
static void do_selfie_search(void) {
    if (g_nodeUrl.isEmpty()) return;
    go(SCR_RESULTS);
    if (!PERSONAL_REFERENCE_SIZE) { ui_text(lbl_result, "no portrait built in (see README)"); return; }
    ui_text(lbl_result, "searching by face ...");

    String bnd = "----cosceneSelfie";
    String pre = "--" + bnd + "\r\n"
                 "Content-Disposition: form-data; name=\"selfie\"; filename=\"selfie.jpg\"\r\n"
                 "Content-Type: image/jpeg\r\n\r\n";
    String post = "\r\n--" + bnd + "--\r\n";
    size_t total = pre.length() + PERSONAL_REFERENCE_SIZE + post.length();
    uint8_t *body = (uint8_t *)ps_malloc(total);
    if (!body) { ui_text(lbl_result, "out of memory"); return; }
    memcpy(body, pre.c_str(), pre.length());
    memcpy(body + pre.length(), PERSONAL_REFERENCE_JPEG, PERSONAL_REFERENCE_SIZE);
    memcpy(body + pre.length() + PERSONAL_REFERENCE_SIZE, post.c_str(), post.length());

    HTTPClient http;
    http.setTimeout(30000);
    if (!http.begin(g_nodeUrl + "/api/search")) { free(body); return; }
    http.addHeader("Content-Type", "multipart/form-data; boundary=" + bnd);
    int code = http.POST(body, total);
    free(body);
    if (code != 200) {
        ui_text(lbl_result, code == 422 ? "no face detected" : "face search HTTP " + String(code));
        http.end();
        return;
    }
    JsonDocument filter;
    filter["results"][0]["photo_id"] = true;
    filter["results"][0]["node"]["id"] = true;
    filter["results"][0]["node"]["name"] = true;
    filter["results"][0]["node"]["url"] = true;
    JsonDocument doc;
    DeserializationError err = deserializeJson(doc, http.getStream(), DeserializationOption::Filter(filter));
    http.end();
    if (err) { ui_text(lbl_result, "bad face response"); return; }
    JsonArray results = doc["results"].as<JsonArray>();
    Serial.printf("[face] portrait -> %d\n", (int)results.size());
    show_results(results, "similar faces");
}

static void on_face_query(lv_event_t *e) {
    if (!queue_action(ACT_SELFIE)) return;
    clear_thumbs();
    ui_text(lbl_result, "searching by face ...");
    go(SCR_RESULTS);
}

// Face channel: use a face already present in a gallery photo, no camera needed.
static void do_face_search(const String &nodeId, int fid) {
    if (g_nodeUrl.isEmpty() || !nodeId.length() || fid <= 0) return;
    HTTPClient http;
    http.setTimeout(30000);
    if (!http.begin(g_nodeUrl + "/api/search")) return;
    http.addHeader("Content-Type", "application/x-www-form-urlencoded");
    String body = "face_node=" + url_encode(nodeId) + "&face_id=" + String(fid) + "&limit=20";
    int code = http.POST(body);
    if (code != 200) {
        ui_text(gal_count, "face search HTTP " + String(code));
        http.end();
        return;
    }
    JsonDocument filter;
    filter["results"][0]["photo_id"] = true;
    filter["results"][0]["node"]["id"] = true;
    filter["results"][0]["node"]["name"] = true;
    filter["results"][0]["node"]["url"] = true;
    JsonDocument doc;
    DeserializationError err = deserializeJson(doc, http.getStream(), DeserializationOption::Filter(filter));
    http.end();
    if (err) { ui_text(gal_count, "bad face response"); return; }
    JsonArray results = doc["results"].as<JsonArray>();
    Serial.printf("[gallery] face node=%s id=%d -> %d\n",
                  nodeId.c_str(), fid, (int)results.size());
    show_results(results, "similar faces");
}

static void on_gallery_face(lv_event_t *e) {
    if (g_galCount == 0) return;
    lv_indev_t *indev = lv_event_get_indev(e);
    lv_point_t tap = {0, 0};
    lv_area_t a;
    lv_obj_get_coords(gal_img, &a);
    g_tapX = g_tapY = -1;
    if (indev) {
        lv_indev_get_point(indev, &tap);
        if (tap.x >= a.x1 && tap.x <= a.x2 && tap.y >= a.y1 && tap.y <= a.y2) {
            g_tapX = (int)(10000L * (tap.x - a.x1) / (a.x2 - a.x1 + 1));
            g_tapY = (int)(10000L * (tap.y - a.y1) / (a.y2 - a.y1 + 1));
        }
    }
    if (queue_action(ACT_GAL_FACE)) ui_text(gal_count, "finding faces in this photo ...");
}

static void gallery_face_search(void) {
    if (g_galCount == 0) return;
    int pid = g_galIds[g_galIndex];
    String base = g_galNode[g_galIndex];
    if (!base.length()) base = g_nodeUrl;
    if (!base.length()) return;

    HTTPClient http;
    http.setTimeout(12000);
    if (!http.begin(base + "/api/photo/" + String(pid) + "/meta")) return;
    int code = http.GET();
    if (code != 200) { http.end(); ui_text(gal_count, "no photo metadata"); return; }
    JsonDocument filter;
    filter["faces"][0]["id"] = true;
    filter["faces"][0]["box"] = true;
    JsonDocument doc;
    DeserializationError err = deserializeJson(doc, http.getStream(), DeserializationOption::Filter(filter));
    http.end();
    if (err) { ui_text(gal_count, "bad photo metadata"); return; }

    // The tap (normalized in on_gallery_face) picks the face the user touched in a
    // group photo; otherwise the largest face is used.
    float nx = g_tapX < 0 ? -1 : g_tapX / 10000.0f, ny = g_tapY < 0 ? -1 : g_tapY / 10000.0f;

    int bestId = 0, hitId = 0;
    float bestArea = 0;
    for (JsonObject f : doc["faces"].as<JsonArray>()) {
        JsonArray b = f["box"].as<JsonArray>();
        float x1 = b[0] | 0.0f, y1 = b[1] | 0.0f;
        float x2 = b[2] | 0.0f, y2 = b[3] | 0.0f;
        float area = (x2 - x1) * (y2 - y1);
        int fid = f["id"] | 0;
        if (fid <= 0) continue;
        if (nx >= x1 && nx <= x2 && ny >= y1 && ny <= y2) hitId = fid;
        if (area >= bestArea) { bestArea = area; bestId = fid; }
    }
    if (hitId > 0) bestId = hitId;
    if (bestId <= 0) {
        ui_text(gal_count, "no face in this photo");
        return;
    }
    String nodeId = g_galNodeId[g_galIndex];
    if (!nodeId.length()) {
        ui_text(gal_count, "missing node id");
        return;
    }
    ui_text(gal_count, "searching similar faces ...");
    do_face_search(nodeId, bestId);
}

static bool do_search(const char *kw) {
    if (g_nodeUrl.isEmpty()) { ui_text(lbl_result, "no node"); return false; }
    go(SCR_RESULTS);
    clear_thumbs();
    ui_text(lbl_result, "searching ...");
    HTTPClient http;
    http.setTimeout(12000);
    if (!http.begin(g_nodeUrl + "/api/search")) return false;
    http.addHeader("Content-Type", "application/x-www-form-urlencoded");
    String body = "q=" + url_encode(kw) + "&limit=20";
    int code = http.POST(body);
    if (code != 200) { ui_text(lbl_result, "search failed: HTTP " + String(code)); http.end(); return false; }
    JsonDocument filter;
    filter["results"][0]["photo_id"] = true;
    filter["results"][0]["node"]["id"] = true;
    filter["results"][0]["node"]["name"] = true;
    filter["results"][0]["node"]["url"] = true;
    JsonDocument doc;
    DeserializationError err = deserializeJson(doc, http.getStream(), DeserializationOption::Filter(filter));
    http.end();
    if (err) { ui_text(lbl_result, "bad json"); return false; }
    JsonArray results = doc["results"].as<JsonArray>();
    Serial.printf("[search] \"%s\" -> %d\n", kw, (int)results.size());
    show_results(results, kw);
    return true;
}

// ------------------------------------------------------------------ this board as a photo node
// The built-in portrait (if any, see personal_reference.h) plus a hot-pluggable TF card. Search,
// thumbnails and indexing on the fastest compute node come from the shared CoSceneNode library.
// Runs in the TF-card task: no I2C here (the IO expander shares the bus with the touch
// controller); its SD chip-select line is set once in setup().
static bool mount_card(void) {
    if (!SD_MMC.setPins(12, 11, 13)) return false; // CLK, CMD, D0
    return SD_MMC.begin("/sdcard", true, false);
}
static void unmount_card(void) { SD_MMC.end(); }

// GET /api/debug/screen: the current LVGL screen as a 24-bit BMP, for checking the UI
// remotely (LAN only, read-only).
static void handleScreen(void) {
    const int W = 800, H = 480;
    String page = photoServer.arg("page");
    int target = page == "voice" ? SCR_VOICE : page == "results" ? SCR_RESULTS :
                 page == "gallery" ? SCR_GALLERY : page == "home" ? SCR_HOME : -1;
    if (target >= 0) { go(target); delay(300); }
    // test hooks: start a search as if tapped and return at once. This web server must stay
    // free to answer the coordinator's fan-out for our own photos; capture again later.
    String q = photoServer.arg("q");
    if (photoServer.arg("action") == "findme") { queue_action(ACT_SELFIE); photoServer.send(202, "text/plain", "started\n"); return; }
    if (q.length()) {
        if (!g_pendingSet) { strncpy(g_pending, q.c_str(), sizeof(g_pending) - 1); g_pendingSet = true; }
        photoServer.send(202, "text/plain", "started\n");
        return;
    }
    uint16_t *px = (uint16_t *)ps_malloc((size_t)W * H * 2);
    uint8_t *row = (uint8_t *)malloc(W * 3);
    bool ok = false;
    if (px && row && lvgl_port_lock(-1)) {
        lv_img_dsc_t dsc;
        ok = lv_snapshot_take_to_buf(lv_scr_act(), LV_IMG_CF_TRUE_COLOR, &dsc, px, (uint32_t)W * H * 2) == LV_RES_OK;
        lvgl_port_unlock();
    }
    if (!ok) {
        free(px); free(row);
        photoServer.send(500, "application/json", "{\"detail\":\"snapshot failed\"}");
        return;
    }
    uint8_t h[54] = {'B', 'M'};
    uint32_t data = (uint32_t)W * H * 3, file = 54 + data, off = 54, hdr = 40, w = W, hh = H, zero = 0;
    uint16_t planes = 1, bpp = 24;
    memcpy(h + 2, &file, 4); memcpy(h + 10, &off, 4); memcpy(h + 14, &hdr, 4);
    memcpy(h + 18, &w, 4); memcpy(h + 22, &hh, 4); memcpy(h + 26, &planes, 2); memcpy(h + 28, &bpp, 2);
    memcpy(h + 30, &zero, 4); memcpy(h + 34, &data, 4);
    photoServer.setContentLength(file);
    photoServer.send(200, "image/bmp", "");
    photoServer.sendContent((const char *)h, 54);
    for (int y = H - 1; y >= 0; y--) {            // BMP rows are bottom-up, BGR
        for (int x = 0; x < W; x++) {
            uint16_t c = px[(size_t)y * W + x];
            row[x * 3 + 0] = (c & 0x1F) << 3;
            row[x * 3 + 1] = ((c >> 5) & 0x3F) << 2;
            row[x * 3 + 2] = (c >> 11) << 3;
        }
        photoServer.sendContent((const char *)row, W * 3);
    }
    free(px); free(row);
}

// Test hook (LAN): the real ASR path (direct, then relay) with ?seconds=N (default 8) of a tone.
static void handleDebugAsr(void) {
    int secs = photoServer.hasArg("seconds") ? photoServer.arg("seconds").toInt() : REC_SECONDS;
    if (secs < 1 || secs > REC_SECONDS) secs = REC_SECONDS;
    size_t n = (size_t)secs * ASR_RATE;
    int16_t *pcm = (int16_t *)ps_malloc(n * 2);
    if (!pcm) { photoServer.send(500, "application/json", "{\"detail\":\"no memory\"}"); return; }
    for (size_t i = 0; i < n; i++) pcm[i] = (int16_t)(3000 * sinf(i * 2 * PI * 440 / ASR_RATE));
    uint32_t t0 = millis();
    String text = voice_asr(pcm, n * 2);
    free(pcm);
    JsonDocument d;
    d["asr_code"] = g_asrCode; d["text"] = text; d["ms"] = millis() - t0;
    d["internal_heap"] = heap_caps_get_free_size(MALLOC_CAP_INTERNAL);
    d["internal_largest"] = heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL);
    String out; serializeJson(d, out);
    photoServer.send(200, "application/json", out);
}

static void photoServerTask(void *arg) {
    for (;;) {
        photoServer.handleClient();
        vTaskDelay(2 / portTICK_PERIOD_MS);
    }
}

static void start_photo_server(void) {
    uint8_t mac[6];
    WiFi.macAddress(mac);
    char id[32];
    snprintf(id, sizeof(id), "esp32-%02x%02x%02x", mac[3], mac[4], mac[5]);
    g_nodeId = id;

    if (PERSONAL_REFERENCE_SIZE)                       // indexed at every boot
        coscene::addEmbedded("me.jpg", PERSONAL_REFERENCE_JPEG, PERSONAL_REFERENCE_SIZE);
    coscene::board.mount = mount_card;
    coscene::board.unmount = unmount_card;
    coscene::board.fs = &SD_MMC;
    photoServer.on("/", HTTP_GET, []() { photoServer.send(200, "text/plain", "CoScene 4.3C photo node\n"); });
    photoServer.on("/api/debug/screen", HTTP_GET, handleScreen);
    photoServer.on("/api/debug/asr", HTTP_GET, handleDebugAsr);
    coscene::begin(photoServer, g_nodeId, "CoScene 4.3C");
    photoServer.begin();
    coscene::announce(MDNS, 8765);
    xTaskCreatePinnedToCore(photoServerTask, "photo-http", 12288, NULL, 1, NULL, 0);
    Serial.printf("[node] listening on http://%s:8765 id=%s\n",
                  WiFi.localIP().toString().c_str(), g_nodeId.c_str());
}

// ------------------------------------------------------------------ lifecycle
void setup() {
    // Anything over 512 bytes goes to the 8 MB PSRAM, which leaves internal RAM for Wi-Fi and
    // the TLS session of the DeepSeek call (~40 KB, needs internal RAM). Without this, LVGL's
    // objects (system heap) left 4-39 KB internal and the direct ASR call failed. The AMOLED
    // does the same (board.h) and its voice was always reliable.
    heap_caps_malloc_extmem_enable(512);
    Serial.begin(115200);
    delay(300);
    Serial.println("\n[coscene] boot");

    static esp_lcd_panel_handle_t panel_handle = NULL;
    static esp_lcd_touch_handle_t tp_handle = NULL;
    DEV_I2C_Init();
    IO_EXTENSION_Init();
    IO_EXTENSION_Output(IO_EXTENSION_IO_4, 1);     // TF card chip select high: SDMMC 1-bit mode
    esp_log_level_set("sdmmc_common", ESP_LOG_NONE);   // "no card" is normal, not an error
    esp_log_level_set("vfs_fat_sdmmc", ESP_LOG_NONE);
    tp_handle = touch_gt911_init(DEV_I2C_Get_Bus_Device());
    panel_handle = waveshare_esp32_s3_rgb_lcd_init();
    waveshare_rgb_lcd_bl_on();
    ESP_ERROR_CHECK(lvgl_port_init(panel_handle, tp_handle));

    if (lvgl_port_lock(-1)) {
        build_home();
        build_results();
        build_gallery();
        build_voice();
        lv_scr_load(g_scr[SCR_HOME]);
        lvgl_port_unlock();
    }

    codec_init();
    microphone_codec_gain_set(30, NULL);
    g_recCap = (size_t)REC_SECONDS * REC_RATE * REC_CH * 2;
    g_recBuf = (int16_t *)heap_caps_malloc(g_recCap, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    Serial.printf("[voice] rec buffer %s (%u KB)\n", g_recBuf ? "ok" : "FAILED",
                  g_recBuf ? (unsigned)(g_recCap / 1024) : 0);

    battery_update();

    if (wifi_connect(20000)) {
        find_node();
        poll_mesh();
        start_photo_server();
    }
}

void loop() {
    static uint32_t lastBeat = 0, lastBat = 0;
    if (millis() - lastBeat > 3000) {
        lastBeat = millis();
        Serial.printf("[hb] t=%lus wifi=%d node=%s\n", (unsigned long)(millis() / 1000),
                      (int)WiFi.status(), g_nodeUrl.c_str());
    }
    if (millis() - lastBat > 5000) { lastBat = millis(); battery_update(); }
    if (coscene::server) {
        if (coscene::statusChanged.exchange(false)) ui_text(lbl_sd, coscene::status);
        if (WiFi.status() == WL_CONNECTED && !g_nodeUrl.isEmpty()) coscene::maybeIndex(g_nodeUrl);
    }

    if (WiFi.status() != WL_CONNECTED) {
        static uint32_t retryAt = 0;
        if (millis() - retryAt > 15000) {
            retryAt = millis();
            Serial.println("[net] retry wifi");
            WiFi.disconnect();
            WiFi.begin(WIFI_SSID, WIFI_PASS);
        }
        delay(50);
        return;
    }

    if (g_nodeUrl.isEmpty()) {
        if (millis() - g_lastPoll > 10000) {
            g_lastPoll = millis();
            if (find_node()) poll_mesh();
        }
        delay(50);
        return;
    }

    if (g_voiceGo && !g_voiceBusy) {
        g_voiceGo = false;
        voice_pipeline();
        g_lastPoll = millis();
    }

    if (g_pendingSet) {
        g_working = true;
        do_search(g_pending);
        g_pendingSet = false;
        g_working = false;
        g_lastPoll = millis();
    }

    Action act = g_action;
    if (act != ACT_NONE) {
        g_working = true;
        int arg = g_actionArg;
        g_action = ACT_NONE;
        switch (act) {
            case ACT_SHARED:   gallery_load(false); gallery_show(0); break;
            case ACT_SELFIE:   do_selfie_search(); break;
            case ACT_GAL_STEP: gallery_show(g_galIndex + arg); break;
            case ACT_GAL_FACE: gallery_face_search(); break;
            case ACT_OPEN_RESULT:
                g_galCount = 0;
                for (int i = 0; i < g_resCount && i < MAX_GALLERY; i++) {
                    g_galIds[i] = g_resIds[i]; g_galNode[i] = g_resNode[i];
                    g_galNodeId[i] = g_resNodeId[i]; g_galName[i] = g_resName[i];
                    g_galCount++;
                }
                gallery_show(arg);
                break;
            default: break;
        }
        g_working = false;
        g_lastPoll = millis();
    }

    if (millis() - g_lastPoll > 5000) poll_mesh();
    delay(20);
}
