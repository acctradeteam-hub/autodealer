package com.lotanalyzer.voice;

import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;
import android.speech.RecognizerIntent;
import android.webkit.JavascriptInterface;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import com.google.mlkit.vision.barcode.common.Barcode;
import com.google.mlkit.vision.codescanner.GmsBarcodeScannerOptions;
import com.google.mlkit.vision.codescanner.GmsBarcodeScanning;
import org.json.JSONObject;

import java.util.ArrayList;

/**
 * «Аукцион: заметки» — список машин на осмотр из программы Lot Analyzer и заметки к ним.
 * Экран — assets/index.html в WebView; кнопка 🎤 вызывает распознавание речи Android (русский),
 * распознанный текст возвращается в страницу. Список и заметки — через ваш закрытый репозиторий GitHub.
 * Кнопка «📷 Скан VIN» — сканер штрихкодов Google; карточка машины — окно программы на Mac (Tailscale) здесь же.
 */
public class MainActivity extends Activity {
    private static final int VOICE = 1;
    private WebView web;
    private String voiceVin = "";
    private String macError = null;             // страница программы на Mac не загрузилась — сказать на главном экране

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        web = new WebView(this);
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);           // заметки и список хранятся в телефоне (localStorage)
        s.setAllowFileAccess(true);
        web.setWebViewClient(new WebViewClient() {
            /** Внутри приложения — свои страницы и программа на Mac (адрес Tailscale 100.x.y.z); остальное (KBB, CarMax …) — в Chrome. */
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest req) {
                Uri u = req.getUrl();
                String host = u.getHost() == null ? "" : u.getHost();
                if ("file".equals(u.getScheme()) || ("http".equals(u.getScheme()) && host.matches("^100\\.\\d+\\.\\d+\\.\\d+$"))) {
                    return false;
                }
                try {
                    startActivity(new Intent(Intent.ACTION_VIEW, u));
                } catch (ActivityNotFoundException e) {
                    send("onScanError", "Не нашлось браузера, чтобы открыть " + u);
                }
                return true;
            }

            /** Программа на Mac не открылась (Tailscale выключен, Mac спит, доступ с телефона выключен) — назад
             *  на главный экран приложения и понятное сообщение вместо системной «Веб-страница недоступна». */
            @Override
            public void onReceivedError(WebView view, WebResourceRequest req, WebResourceError err) {
                if (!req.isForMainFrame() || "file".equals(req.getUrl().getScheme())) {
                    return;
                }
                macError = String.valueOf(err.getDescription());
                if (view.canGoBack()) {
                    view.goBack();
                } else {
                    view.loadUrl("file:///android_asset/index.html");
                }
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                if (macError != null && url != null && url.startsWith("file:")) {
                    String desc = macError;
                    macError = null;
                    send("onMacError", desc);
                }
            }
        });
        web.addJavascriptInterface(new Bridge(), "Native");
        setContentView(web);
        if (state != null) {
            web.restoreState(state);
        } else {
            web.loadUrl("file:///android_asset/index.html");
        }
    }

    @Override
    protected void onSaveInstanceState(Bundle out) {
        super.onSaveInstanceState(out);
        web.saveState(out);
    }

    @Override
    public void onBackPressed() {
        if (web.canGoBack()) {
            web.goBack();
        } else {
            super.onBackPressed();
        }
    }

    private class Bridge {
        /** «🖥 Программа на Mac»: адрес программы (Tailscale) — в Chrome: там вход по PIN, PDF и печать списка. */
        @JavascriptInterface
        public void open(String url) {
            if (url == null || !url.matches("^https?://\\S+$")) {
                return;
            }
            runOnUiThread(() -> {
                try {
                    startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(url)));
                } catch (ActivityNotFoundException e) {
                    send("onVoiceError", "Не нашлось браузера, чтобы открыть " + url);
                }
            });
        }

        /** «📷 Скан VIN»: сканер штрихкодов Google (наклейка с VIN на стойке двери) → onScan(текст) в странице. */
        @JavascriptInterface
        public void scan() {
            runOnUiThread(() -> {
                GmsBarcodeScannerOptions options = new GmsBarcodeScannerOptions.Builder()
                        .setBarcodeFormats(Barcode.FORMAT_CODE_39, Barcode.FORMAT_CODE_128, Barcode.FORMAT_QR_CODE,
                                Barcode.FORMAT_DATA_MATRIX, Barcode.FORMAT_PDF417)
                        .enableAutoZoom()                         // штрихкод далеко — сканер приблизит сам
                        .build();
                GmsBarcodeScanning.getClient(MainActivity.this, options).startScan()
                        .addOnSuccessListener(code -> send("onScan", code.getRawValue() == null ? "" : code.getRawValue()))
                        .addOnCanceledListener(() -> send("onScanError", ""))
                        .addOnFailureListener(e -> send("onScanError",
                                "Сканер не запустился: " + e.getMessage() + ". Нужны сервисы Google Play и интернет при первом запуске."));
            });
        }

        @JavascriptInterface
        public void voice(String vin) {
            runOnUiThread(() -> {
                voiceVin = vin;
                Intent i = new Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH);
                i.putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM);
                i.putExtra(RecognizerIntent.EXTRA_LANGUAGE, "ru-RU");
                i.putExtra(RecognizerIntent.EXTRA_PROMPT, "Говорите заметку к машине");
                try {
                    startActivityForResult(i, VOICE);
                } catch (ActivityNotFoundException e) {
                    send("onVoiceError", "На телефоне нет распознавания речи: установите приложение Google и включите голосовой ввод.");
                }
            });
        }
    }

    @Override
    protected void onActivityResult(int request, int result, Intent data) {
        super.onActivityResult(request, result, data);
        if (request != VOICE) {
            return;
        }
        if (result == RESULT_OK && data != null) {
            ArrayList<String> said = data.getStringArrayListExtra(RecognizerIntent.EXTRA_RESULTS);
            if (said != null && !said.isEmpty()) {
                send("onVoice", voiceVin, said.get(0));
            }
        }
    }

    /** Вызов функции страницы со строковыми аргументами (экранированы как JSON). */
    private void send(String fn, String... args) {
        StringBuilder js = new StringBuilder(fn).append("(");
        for (int k = 0; k < args.length; k++) {
            if (k > 0) {
                js.append(",");
            }
            js.append(JSONObject.quote(args[k]));
        }
        js.append(")");
        web.post(() -> web.evaluateJavascript(js.toString(), null));
    }
}
