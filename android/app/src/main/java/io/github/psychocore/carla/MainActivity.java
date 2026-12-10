package io.github.psychocore.carla;

import android.app.Activity;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.graphics.Color;
import android.graphics.Typeface;
import android.net.Uri;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.text.InputType;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.webkit.CookieManager;
import android.webkit.JavascriptInterface;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;

/**
 * PSYCHO-C.A.R.L.A. phone client.
 *
 * The assistant runs on your PC; this app only shows her phone page (/m) and keeps you signed in.
 * It stores the PC's address and the pairing key on the phone, trades the key for a sign-in cookie
 * (/auth/login) and loads the page in a WebView that is locked to that one address.
 */
public class MainActivity extends Activity {

    private static final String PREFS = "carla";
    private static final String K_URL = "url";
    private static final String K_KEY = "key";

    private static final int BG = Color.parseColor("#070B14");
    private static final int PANEL = Color.parseColor("#0C1422");
    private static final int CYAN = Color.parseColor("#00E5FF");
    private static final int TEXT = Color.parseColor("#EAF4FF");
    private static final int DIM = Color.parseColor("#8FA6C4");
    private static final int RED = Color.parseColor("#FF6B7A");

    private SharedPreferences prefs;
    private WebView web;
    private String baseUrl = "";
    private long lastRelogin = 0;

    // pairing form widgets (only valid while the form is showing)
    private EditText urlBox;
    private EditText keyBox;
    private TextView statusView;
    private Button connectBtn;

    // ------------------------------------------------------------------ lifecycle
    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        prefs = getSharedPreferences(PREFS, MODE_PRIVATE);
        if (!handlePairIntent(getIntent())) {
            startFromSaved();
        }
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        handlePairIntent(intent);
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (web != null) web.onResume();
    }

    @Override
    protected void onPause() {
        if (web != null) web.onPause();
        CookieManager.getInstance().flush();
        super.onPause();
    }

    @Override
    protected void onDestroy() {
        destroyWeb();
        super.onDestroy();
    }

    @Override
    @SuppressWarnings("deprecation")
    public void onBackPressed() {
        if (web != null && web.canGoBack()) {
            web.goBack();
        } else {
            super.onBackPressed();
        }
    }

    // ------------------------------------------------------------------ start / pairing
    private void startFromSaved() {
        String url = prefs.getString(K_URL, "");
        String key = prefs.getString(K_KEY, "");
        if (url.isEmpty() || key.isEmpty()) {
            showPairForm("", "", "");
        } else {
            showWeb(url);
        }
    }

    /** carla://pair?url=...&key=... opened from the QR code. Returns true if it was one. */
    private boolean handlePairIntent(Intent intent) {
        if (intent == null) return false;
        Uri data = intent.getData();
        if (data == null || !"carla".equals(data.getScheme()) || !"pair".equals(data.getHost())) return false;
        String url = data.getQueryParameter("url");
        String key = data.getQueryParameter("key");
        showPairForm(url == null ? "" : url, key == null ? "" : key, "");
        if (url != null && key != null && !url.isEmpty() && !key.isEmpty()) {
            connect(url, key);
        }
        return true;
    }

    private static String normalizeUrl(String raw) {
        String u = raw == null ? "" : raw.trim();
        if (u.isEmpty()) throw new IllegalArgumentException("Type the address shown on your PC.");
        boolean hadScheme = u.contains("://");
        if (!hadScheme) u = "http://" + u;
        Uri uri = Uri.parse(u);
        String scheme = uri.getScheme() == null ? "" : uri.getScheme().toLowerCase();
        if (!scheme.equals("http") && !scheme.equals("https")) {
            throw new IllegalArgumentException("The address must start with http:// or https://");
        }
        String host = uri.getHost();
        if (host == null || host.isEmpty()) throw new IllegalArgumentException("That address is not valid.");
        int port = uri.getPort();
        if (port <= 0 && !hadScheme) port = 8787;          // C.A.R.L.A.'s default port
        return scheme + "://" + host + (port > 0 ? ":" + port : "");
    }

    /** Trade the key for the sign-in cookie; on success save the pairing and open the page. */
    private void connect(final String rawUrl, final String rawKey) {
        final String url;
        try {
            url = normalizeUrl(rawUrl);
        } catch (IllegalArgumentException e) {
            setStatus(e.getMessage(), true);
            return;
        }
        final String key = rawKey == null ? "" : rawKey.trim();
        if (key.isEmpty()) {
            setStatus("Type the pairing key.", true);
            return;
        }
        setBusy(true);
        setStatus("Connecting to " + url + " ...", false);
        new Thread(new Runnable() {
            @Override
            public void run() {
                final Result r = signIn(url, key);
                runOnUiThread(new Runnable() {
                    @Override
                    public void run() {
                        if (isDestroyed()) return;
                        if (r.ok) {
                            prefs.edit().putString(K_URL, url).putString(K_KEY, key).apply();
                            showWeb(url);
                        } else {
                            setBusy(false);
                            setStatus(r.message, true);
                        }
                    }
                });
            }
        }, "carla-signin").start();
    }

    private static final class Result {
        final boolean ok;
        final boolean keyRejected;
        final String message;

        Result(boolean ok, String message) {
            this(ok, false, message);
        }

        Result(boolean ok, boolean keyRejected, String message) {
            this.ok = ok;
            this.keyRejected = keyRejected;
            this.message = message;
        }
    }

    private static String jsonString(String s) {
        StringBuilder b = new StringBuilder("\"");
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            if (c == '"' || c == '\\') b.append('\\').append(c);
            else if (c < 0x20) b.append(String.format("\\u%04x", (int) c));
            else b.append(c);
        }
        return b.append('"').toString();
    }

    /** POST /auth/login and put the returned cookie into the WebView's cookie jar. Runs off the UI thread. */
    private Result signIn(String url, String key) {
        HttpURLConnection c = null;
        try {
            c = (HttpURLConnection) new URL(url + "/auth/login").openConnection();
            c.setConnectTimeout(8000);
            c.setReadTimeout(15000);
            c.setInstanceFollowRedirects(false);
            c.setRequestMethod("POST");
            c.setDoOutput(true);
            c.setRequestProperty("Content-Type", "application/json");
            byte[] body = ("{\"key\":" + jsonString(key) + "}").getBytes(StandardCharsets.UTF_8);
            OutputStream out = c.getOutputStream();
            out.write(body);
            out.close();
            int code = c.getResponseCode();
            if (code == 200) {
                List<String> cookies = new ArrayList<String>();
                for (Map.Entry<String, List<String>> e : c.getHeaderFields().entrySet()) {
                    if (e.getKey() != null && e.getKey().equalsIgnoreCase("set-cookie")) cookies.addAll(e.getValue());
                }
                CookieManager cm = CookieManager.getInstance();
                cm.setAcceptCookie(true);
                for (String cookie : cookies) cm.setCookie(url, cookie);
                cm.flush();
                return new Result(true, "");
            }
            if (code == 401) return new Result(false, true, "That key is not right. Copy it again from Phone on the PC.");
            if (code == 429) return new Result(false, "Too many wrong keys. Wait a minute and try again.");
            return new Result(false, "The PC answered with an error (" + code + "). Is that address C.A.R.L.A.?");
        } catch (java.net.SocketTimeoutException e) {
            return new Result(false, "No answer from " + url + ". Same Wi-Fi (or VPN)? Is C.A.R.L.A. running?");
        } catch (java.io.IOException e) {
            return new Result(false, "Could not reach " + url + ". Check that C.A.R.L.A. is running with "
                    + "\"Let my phone connect\" switched on, and that the phone is on the same network.");
        } catch (RuntimeException e) {
            return new Result(false, "Could not connect: " + e.getMessage());
        } finally {
            if (c != null) c.disconnect();
        }
    }

    // ------------------------------------------------------------------ the page
    private boolean sameOrigin(Uri u) {
        Uri base = Uri.parse(baseUrl);
        return u != null && base.getScheme() != null && base.getScheme().equalsIgnoreCase(u.getScheme())
                && base.getHost() != null && base.getHost().equalsIgnoreCase(u.getHost())
                && effectivePort(base) == effectivePort(u);
    }

    private static int effectivePort(Uri u) {
        if (u.getPort() > 0) return u.getPort();
        return "https".equalsIgnoreCase(u.getScheme()) ? 443 : 80;
    }

    @SuppressWarnings("SetJavaScriptEnabled")
    private void showWeb(String url) {
        baseUrl = url;
        destroyWeb();
        web = new WebView(this);
        web.setBackgroundColor(BG);
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(false);
        s.setUserAgentString(s.getUserAgentString() + " CarlaApp/1");
        CookieManager.getInstance().setAcceptCookie(true);
        web.addJavascriptInterface(new Bridge(), "CarlaApp");
        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest req) {
                Uri u = req.getUrl();
                if (!sameOrigin(u)) {                       // never browse away from the PC inside this window
                    try {
                        startActivity(new Intent(Intent.ACTION_VIEW, u));
                    } catch (RuntimeException ignored) {
                        // no browser installed: nothing to do
                    }
                    return true;
                }
                String path = u.getPath() == null ? "" : u.getPath();
                if (path.equals("/login")) {                // the cookie expired or the key changed
                    new Handler(Looper.getMainLooper()).post(new Runnable() {
                        @Override
                        public void run() {
                            relogin();
                        }
                    });
                    return true;
                }
                return false;
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest req, WebResourceError err) {
                if (req.isForMainFrame()) {
                    final String msg = "Could not reach " + baseUrl + "\n\n" + err.getDescription()
                            + "\n\nIs the PC on, is C.A.R.L.A. running, and are you on the same network (or VPN)?";
                    new Handler(Looper.getMainLooper()).post(new Runnable() {
                        @Override
                        public void run() {
                            showError(msg);
                        }
                    });
                }
            }
        });
        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(BG);
        root.addView(web, new FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT));
        setContentView(root);
        web.loadUrl(baseUrl + "/m");
    }

    private void destroyWeb() {
        if (web != null) {
            WebView old = web;
            web = null;
            ViewGroup parent = old.getParent() instanceof ViewGroup ? (ViewGroup) old.getParent() : null;
            if (parent != null) parent.removeView(old);        // detach before destroy(), as Android requires
            old.removeJavascriptInterface("CarlaApp");
            old.stopLoading();
            old.destroy();
        }
    }

    /** Sign in again with the saved key (once per few seconds), then reload; pair again if it is refused. */
    private void relogin() {
        long now = System.currentTimeMillis();
        if (now - lastRelogin < 5000) return;
        lastRelogin = now;
        final String url = prefs.getString(K_URL, "");
        final String key = prefs.getString(K_KEY, "");
        if (url.isEmpty() || key.isEmpty()) {
            showPairForm("", "", "Please pair again.");
            return;
        }
        new Thread(new Runnable() {
            @Override
            public void run() {
                final Result r = signIn(url, key);
                runOnUiThread(new Runnable() {
                    @Override
                    public void run() {
                        if (isDestroyed()) return;
                        if (r.ok && web != null) {
                            web.loadUrl(baseUrl + "/m");
                        } else if (!r.ok && r.keyRejected) {
                            prefs.edit().remove(K_KEY).apply();
                            showPairForm(url, "", "The PC no longer accepts this phone's key (was it changed?). Pair again.");
                        } else if (!r.ok) {
                            showError(r.message);
                        }
                    }
                });
            }
        }, "carla-relogin").start();
    }

    /** Called from the page (the menu's "Sign out" / "Unpair this phone"). */
    private final class Bridge {
        @JavascriptInterface
        public void unpair() {
            forget();
        }

        @JavascriptInterface
        public void signedOut() {
            forget();
        }

        private void forget() {
            prefs.edit().clear().apply();                     // synchronous enough: the page reads nothing from it
            CookieManager.getInstance().removeAllCookies(null);
            CookieManager.getInstance().flush();
            runOnUiThread(new Runnable() {
                @Override
                public void run() {
                    showPairForm("", "", "Unpaired.");
                }
            });
        }
    }

    // ------------------------------------------------------------------ native screens
    private TextView label(String text, int sp, int color, boolean bold) {
        TextView t = new TextView(this);
        t.setText(text);
        t.setTextSize(sp);
        t.setTextColor(color);
        if (bold) t.setTypeface(Typeface.DEFAULT_BOLD);
        return t;
    }

    private int dp(int v) {
        return Math.round(v * getResources().getDisplayMetrics().density);
    }

    private EditText field(String hint, int inputType) {
        EditText e = new EditText(this);
        e.setHint(hint);
        e.setHintTextColor(Color.parseColor("#55688A"));
        e.setTextColor(TEXT);
        e.setTextSize(16);
        e.setSingleLine(true);
        e.setInputType(inputType);
        e.setBackgroundColor(Color.parseColor("#050A12"));
        e.setPadding(dp(14), dp(14), dp(14), dp(14));
        return e;
    }

    private Button button(String text, boolean primary) {
        Button b = new Button(this);
        b.setText(text);
        b.setAllCaps(false);
        b.setTextSize(16);
        b.setTextColor(primary ? Color.parseColor("#001018") : TEXT);
        b.setBackgroundColor(primary ? CYAN : Color.parseColor("#121C2E"));
        return b;
    }

    private LinearLayout.LayoutParams full(int topDp) {
        LinearLayout.LayoutParams p = new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT);
        p.topMargin = dp(topDp);
        return p;
    }

    private void showPairForm(String url, String key, String message) {
        destroyWeb();
        LinearLayout col = new LinearLayout(this);
        col.setOrientation(LinearLayout.VERTICAL);
        col.setPadding(dp(22), dp(48), dp(22), dp(24));
        col.setBackgroundColor(PANEL);

        col.addView(label("C.A.R.L.A.", 26, CYAN, true));
        col.addView(label("Pair this phone with your PC", 15, DIM, false), full(4));
        col.addView(label("On the PC open C.A.R.L.A., press Phone, switch on \"Let my phone connect\" and "
                + "restart her. Then scan the code with this phone's camera, or type the address and key below.",
                13, DIM, false), full(14));

        urlBox = field("http://192.168.1.5:8787", InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        urlBox.setText(url);
        col.addView(urlBox, full(18));

        keyBox = field("pairing key", InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD
                | InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS);
        keyBox.setText(key);
        col.addView(keyBox, full(10));

        connectBtn = button("Connect", true);
        connectBtn.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                connect(urlBox.getText().toString(), keyBox.getText().toString());
            }
        });
        col.addView(connectBtn, full(14));

        Button paste = button("Paste pairing link", false);
        paste.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                pasteLink();
            }
        });
        col.addView(paste, full(8));

        statusView = label(message, 14, DIM, false);
        col.addView(statusView, full(16));

        ScrollView scroll = new ScrollView(this);
        scroll.setFillViewport(true);
        scroll.setBackgroundColor(PANEL);
        scroll.addView(col);
        setContentView(scroll);
    }

    private void pasteLink() {
        ClipboardManager cm = (ClipboardManager) getSystemService(Context.CLIPBOARD_SERVICE);
        ClipData clip = cm == null ? null : cm.getPrimaryClip();
        CharSequence text = clip != null && clip.getItemCount() > 0 ? clip.getItemAt(0).coerceToText(this) : null;
        Uri u = text == null ? null : Uri.parse(text.toString().trim());
        if (u != null && "carla".equals(u.getScheme()) && "pair".equals(u.getHost())
                && u.getQueryParameter("url") != null && u.getQueryParameter("key") != null) {
            urlBox.setText(u.getQueryParameter("url"));
            keyBox.setText(u.getQueryParameter("key"));
            connect(u.getQueryParameter("url"), u.getQueryParameter("key"));
        } else {
            setStatus("There is no pairing link on the clipboard. On the PC press \"Copy link\" in Phone, "
                    + "send it to this phone and copy it.", true);
        }
    }

    private void showError(String message) {
        destroyWeb();
        LinearLayout col = new LinearLayout(this);
        col.setOrientation(LinearLayout.VERTICAL);
        col.setGravity(Gravity.CENTER_HORIZONTAL);
        col.setPadding(dp(22), dp(72), dp(22), dp(24));
        col.setBackgroundColor(PANEL);
        col.addView(label("C.A.R.L.A.", 26, CYAN, true));
        col.addView(label(message, 15, RED, false), full(18));
        Button retry = button("Try again", true);
        retry.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                startFromSaved();
            }
        });
        col.addView(retry, full(22));
        Button repair = button("Pair again", false);
        repair.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                showPairForm(prefs.getString(K_URL, ""), "", "");
            }
        });
        col.addView(repair, full(8));
        setContentView(col);
    }

    private void setStatus(String text, boolean error) {
        if (statusView != null) {
            statusView.setText(text);
            statusView.setTextColor(error ? RED : DIM);
        }
        if (error) setBusy(false);
    }

    private void setBusy(boolean busy) {
        if (connectBtn != null) {
            connectBtn.setEnabled(!busy);
            connectBtn.setAlpha(busy ? 0.5f : 1f);
        }
    }
}
