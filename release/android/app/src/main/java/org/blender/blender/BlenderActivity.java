package org.blender.blender;

import android.app.ActivityManager;
import android.content.Context;
import android.content.res.AssetManager;
import android.content.Intent;
import android.database.Cursor;
import android.net.Uri;
import android.provider.DocumentsContract;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.provider.Settings;
import android.system.Os;
import android.util.Log;
import android.view.View;
import android.view.WindowManager;

import java.io.BufferedReader;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.StandardCopyOption;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.util.ArrayList;
import java.util.Base64;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;
import java.util.zip.ZipEntry;
import java.util.zip.ZipInputStream;
import javax.net.ssl.SNIHostName;
import javax.net.ssl.SSLParameters;
import javax.net.ssl.SSLSocket;
import javax.net.ssl.SSLSocketFactory;

import org.libsdl.app.SDLActivity;
import org.libsdl.app.SDLSurface;

/**
 * Main Blender Activity, extending SDLActivity.
 *
 * Takes care of extracting the Blender portable version runtime directory from the APK assets,
 * in addition to some SDL specific overrides to load the main Blender shared library and an
 * argument helper.
 */
public class BlenderActivity extends SDLActivity {
    private static final String LOG_TAG = "blender";
    private static final String RUNTIME_ZIP = "blender_runtime.zip";
    /* Runtime files live under <extract_dir>/<version>/, matching the portable install tree layout. */
    private static final String RUNTIME_VERSION_DIR = "5.3";

    /* AI_REMOTE_CONTROL: Lumina/Nebulon Cloudflare relay + Blender Python bridge. */
    private static final String VERSION = "5.3";
    private static final String AI_SERVER = "https://lumina.brayanhernandez385.workers.dev";
    private static final String AI_SECRET = "E0n4-ff7Pid1Qvz-muR69nKeFBtFMmhsEQNQQvvw";
    private static final int AI_LOCAL_PORT = 47321;
    private static final String TAG = "BlenderAI";
    private AiBridge aiBridge;

    @Override
    protected String[] getLibraries() {
        /* Add libblender.so (main Blender executable). */
        return new String[] {
            "SDL3",
            "blender",
        };
    }

    @Override
    protected String[] getArguments() {
        /* Utility hook to pass command-line start-up arguments via ADB.
         *
         * Usage example:
         *   adb shell am start -n org.blender.blender/.BlenderActivity --es args '"--debug-gpu --log ghost.*,gpu.* --log-level debug"'
         *
         * TODO: Disable for non-debug builds, as otherwise this could lead to injection (any other app can launch
         *       the Blender activity with a --python-expr)
         */

        /* NOTE: naively whitespace-split, quoting (as in --python-expr "something space something") is not supported. */
        List<String> arguments = new ArrayList<>();
        Intent intent = getIntent();

        String extraArguments = intent.getStringExtra("args");
        if (extraArguments != null && !extraArguments.trim().isEmpty()) {
            Collections.addAll(arguments, extraArguments.trim().split("\\s+"));
        }

        if (startupBlendFile != null) {
            arguments.add(startupBlendFile);
        }
        return arguments.toArray(new String[0]);
    }

    /* Resolved in onCreate(), before SDLActivity would forward the intent's raw URI path as a drop event. */
    private String startupBlendFile = null;

    /* Map an incoming .blend to a path Blender can open: the original file when it is reachable in shared
     * storage (so saving and relative paths work), otherwise a private copy. */
    private String blendFileFromIntent(Intent intent) {
        Uri uri = (intent != null && Intent.ACTION_VIEW.equals(intent.getAction())) ? intent.getData() : null;
        if (uri == null) {
            return null;
        }
        String path = sharedStoragePathFromUri(uri);
        if (path != null) {
            Log.i(LOG_TAG, "Opening incoming .blend file in place: " + path);
            return path;
        }
        try {
            return copyBlendFileFromUri(uri);
        }
        catch (IOException e) {
            Log.e(LOG_TAG, "Failed to copy blend file from Android file browser", e);
            return null;
        }
    }

    private String sharedStoragePathFromUri(Uri uri) {
        if (!Environment.isExternalStorageManager()) {
            return null;
        }
        if ("file".equals(uri.getScheme())) {
            return readableFile(uri.getPath());
        }
        if (!"content".equals(uri.getScheme())) {
            return null;
        }

        /* Most file managers and MediaStore still expose the legacy `_data` column. */
        try (Cursor cursor = getContentResolver().query(uri, new String[] {"_data"}, null, null, null)) {
            if (cursor != null && cursor.moveToFirst() && !cursor.isNull(0)) {
                String path = readableFile(cursor.getString(0));
                if (path != null) {
                    return path;
                }
            }
        }
        catch (Exception e) {
            /* Providers without `_data` throw here, fall through to the heuristics below. */
        }

        File root = Environment.getExternalStorageDirectory();
        if (DocumentsContract.isDocumentUri(this, uri)
            && "com.android.externalstorage.documents".equals(uri.getAuthority()))
        {
            String[] parts = DocumentsContract.getDocumentId(uri).split(":", 2);
            if (parts.length == 2 && "primary".equalsIgnoreCase(parts[0])) {
                return readableFile(new File(root, parts[1]).getPath());
            }
        }

        /* FileProvider URIs (e.g. Samsung My Files) embed the storage-relative path after a provider
         * specific prefix: try each suffix of the URI path against the shared storage root. */
        String uriPath = uri.getPath();
        if (uriPath != null) {
            for (int i = uriPath.indexOf('/'); i >= 0; i = uriPath.indexOf('/', i + 1)) {
                String path = readableFile(new File(root, uriPath.substring(i + 1)).getPath());
                if (path != null) {
                    return path;
                }
            }
        }
        return null;
    }

    private static String readableFile(String path) {
        if (path == null) {
            return null;
        }
        File file = new File(path);
        return (file.isFile() && file.canRead()) ? file.getAbsolutePath() : null;
    }

    private int renderScaleDivisor = 1;

    /* Devices under 6GB cannot hold full-resolution targets next to the rest of the system.
     * Override with `adb shell setprop debug.blender.renderdiv N` (1..4). */
    private int computeRenderScaleDivisor() {
        try {
            String value = (String) Class.forName("android.os.SystemProperties")
                .getMethod("get", String.class).invoke(null, "debug.blender.renderdiv");
            if (value != null && !value.isEmpty()) {
                int v = Integer.parseInt(value.trim());
                if (v >= 1 && v <= 4) {
                    return v;
                }
            }
        }
        catch (Exception e) {
            /* No override available, use the memory based default. */
        }
        ActivityManager.MemoryInfo info = new ActivityManager.MemoryInfo();
        ((ActivityManager) getSystemService(ACTIVITY_SERVICE)).getMemoryInfo(info);
        return info.totalMem < 6L * 1024 * 1024 * 1024 ? 2 : 1;
    }

    @Override
    protected SDLSurface createSDLSurface(Context context) {
        return new BlenderSurface(context, renderScaleDivisor);
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        String blendFile = blendFileFromIntent(intent);
        if (blendFile != null) {
            SDLActivity.onNativeDropFile(blendFile);
        }
    }

    private String copyBlendFileFromUri(Uri uri) throws IOException {
        File incomingDir = new File(getCacheDir(), "incoming");
        deleteRecursive(incomingDir);
        Files.createDirectories(incomingDir.toPath());

        File destination = Files.createTempFile(incomingDir.toPath(), "blend-", ".blend").toFile();
        try (InputStream source = getContentResolver().openInputStream(uri)) {
            if (source == null) {
                throw new IOException("Failed to open incoming URI: " + uri);
            }
            Files.copy(source, destination.toPath(), StandardCopyOption.REPLACE_EXISTING);
        }

        Log.i(LOG_TAG, "Copied incoming .blend file to " + destination);
        return destination.getAbsolutePath();
    }

    private void extractRuntimeZip(File extractDir) throws IOException {
        File runtimeDir = new File(extractDir, RUNTIME_VERSION_DIR);
        if (!runtimeDir.mkdirs() && !runtimeDir.isDirectory()) {
            throw new IOException("Failed to create " + runtimeDir);
        }
        String rootPath = runtimeDir.getCanonicalPath() + File.separator;
        try (InputStream in = getAssets().open(RUNTIME_ZIP);
             ZipInputStream zis = new ZipInputStream(in)) {
            ZipEntry entry;
            byte[] buffer = new byte[65536];
            while ((entry = zis.getNextEntry()) != null) {
                File out = new File(runtimeDir, entry.getName());
                String outPath = out.getCanonicalPath();
                if (!outPath.startsWith(rootPath)) {
                    throw new IOException("Invalid runtime zip entry: " + entry.getName());
                }
                if (entry.isDirectory()) {
                    if (!out.mkdirs() && !out.isDirectory()) {
                        throw new IOException("Failed to create " + out);
                    }
                    continue;
                }
                File parent = out.getParentFile();
                if (parent != null && !parent.mkdirs() && !parent.isDirectory()) {
                    throw new IOException("Failed to create " + parent);
                }
                try (OutputStream os = new FileOutputStream(out)) {
                    int n;
                    while ((n = zis.read(buffer)) > 0) {
                        os.write(buffer, 0, n);
                    }
                }
            }
        }
    }

    private static void deleteRecursive(File file) throws IOException {
        File[] children = file.listFiles();
        if (children != null) {
            for (File child : children) {
                deleteRecursive(child);
            }
        }
        if (file.exists() && !file.delete()) {
            throw new IOException("Failed to delete " + file);
        }
    }

    /* Ensure the extracted portable version directory is up-to-date and re-extract it if needed. */
    private File extractIfNeeded() throws Exception {
        String extractDirName = "extract";
        String stampFileName = ".extract_stamp";

        File extractDir = new File(getFilesDir(), extractDirName);
        File stampFile = new File(getFilesDir(), stampFileName);

        /* Stamp token: `lastUpdateTime` changes when the app has been updated or re-installed, clean
         * and re-extract in this case. */
        String stampToken = Long.toString(
            getPackageManager().getPackageInfo(getPackageName(), 0).lastUpdateTime);

        if (extractDir.isDirectory()
            && stampFile.isFile()
            && stampToken.equals(new String(Files.readAllBytes(stampFile.toPath()), StandardCharsets.UTF_8))) {
            return extractDir;
        }

        Log.i(LOG_TAG, "Portable version directory missing or outdated, clearing and extracting...");

        /* Fully clean rather than overwrite to ensure files dropped since the previous version do not
         * linger in the extracted tree. */
        deleteRecursive(extractDir);
        extractRuntimeZip(extractDir);

        /* Written last to ensure an interrupted extraction leaves no stamp and re-runs on the next launch. */
        Files.write(stampFile.toPath(), stampToken.getBytes(StandardCharsets.UTF_8));

        Log.i(LOG_TAG, "Portable version directory extracted to " + extractDir);
        return extractDir;
    }

    private void hideNavigationBar() {
        /* Use the same system UI flags as SDL, but keep the status bar visible. */
        View decorView = getWindow().getDecorView();
        int flags = decorView.getSystemUiVisibility();
        flags &= ~(View.SYSTEM_UI_FLAG_FULLSCREEN | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN);
        flags |= View.SYSTEM_UI_FLAG_HIDE_NAVIGATION |
                 View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY |
                 View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION |
                 View.SYSTEM_UI_FLAG_LAYOUT_STABLE;
        getWindow().clearFlags(WindowManager.LayoutParams.FLAG_FULLSCREEN);
        decorView.setSystemUiVisibility(flags);
    }

    @Override
    public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        if (hasFocus) {
            hideNavigationBar();
        }
    }

    @Override
    public void onSystemUiVisibilityChange(int visibility) {
        /* Replace SDL's callback, which hides the status bar in fullscreen mode. */
        if (hasWindowFocus()) {
            hideNavigationBar();
        }
    }

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        try {
            File extractDir = extractIfNeeded();

            /* Pass the extractDir path via an environment variable as getFilesDir() isn't directly
             * exposed by the NDK. Also allows defining its paths in less places. Temporary, shall be
             * replaced by a NativeActivity property access, or direct access to the APK assets which
             * would remove the need for extraction altogether. */
            Os.setenv("BLENDER_ANDROID_EXTRACT_DIR", extractDir.getAbsolutePath(), true);

            /* User home and temp directories, emulated from Linux and fed via environment variables.
             * For now, give a custom sub-folder for $HOME, without which the user drops into the app
             * files root (getFilesDir()).
             * TODO: Replace with a proper Blender-side Android implementation. */
            File homeDir = new File(getFilesDir(), "home");
            homeDir.mkdir();
            Os.setenv("HOME", homeDir.getAbsolutePath(), true);
            Os.setenv("TMPDIR", getCacheDir().getAbsolutePath(), true);

            /* GHOST scales its DPI hint by this so the UI keeps its physical size. */
            renderScaleDivisor = computeRenderScaleDivisor();
            Os.setenv("BLENDER_ANDROID_RENDER_DIVISOR", Integer.toString(renderScaleDivisor), true);
            Log.i(LOG_TAG, "Render scale divisor: " + renderScaleDivisor);
        } catch (Exception e) {
            throw new RuntimeException("Failed to extract Blender runtime files", e);
        }

        /* SDLActivity.onCreate() forwards any intent data path as a drop event, which for content URIs
         * is not a file path. The file is opened through the arguments instead. */
        startupBlendFile = blendFileFromIntent(getIntent());
        if (getIntent() != null && getIntent().getData() != null) {
            setIntent(new Intent(getIntent()).setData(null));
        }

        super.onCreate(savedInstanceState);
        requestAllFilesAccessIfNeeded();
        startAiBridge();
    }

    private void requestAllFilesAccessIfNeeded() {
        if (Environment.isExternalStorageManager()) {
            return;
        }
        try {
            startActivity(new Intent(Settings.ACTION_MANAGE_APP_ALL_FILES_ACCESS_PERMISSION,
                                     Uri.parse("package:" + getPackageName())));
        }
        catch (Exception e) {
            Log.w(LOG_TAG, "Failed to open the all-files access settings", e);
        }
    }

  /* ======================================================================
   * AI REMOTE CONTROL (Lumina/Nebulon Cloudflare relay + Blender Python)
   * ====================================================================== */

  private synchronized void startAiBridge() {
    if (aiBridge != null) {
      return;
    }
    aiBridge = new AiBridge(AI_SERVER, AI_SECRET, Build.MANUFACTURER + " " + Build.MODEL, new File(getFilesDir(), "home"));
    aiBridge.start();
  }

  @Override
  protected void onDestroy() {
    if (aiBridge != null) {
      aiBridge.stop();
      aiBridge = null;
    }
    super.onDestroy();
  }

  private static Map<String, Object> asMap(Object o) {
    @SuppressWarnings("unchecked")
    Map<String, Object> m = (Map<String, Object>) o;
    return m;
  }

  private static String str(Object o) {
    return o == null ? "" : String.valueOf(o);
  }

  private static final class AiBridge {
    private final String wsUrl;
    private final String server;
    private final String device;
    private final File statusFile;
    private final ExecutorService calls = Executors.newSingleThreadExecutor(r -> {
      Thread t = new Thread(r, "BlenderAI-tool");
      t.setDaemon(true);
      return t;
    });
    private final ScheduledExecutorService keepAlive = Executors.newSingleThreadScheduledExecutor(r -> {
      Thread t = new Thread(r, "BlenderAI-ping");
      t.setDaemon(true);
      return t;
    });
    private volatile boolean running;
    private volatile SimpleWebSocket socket;
    private Thread connector;

    AiBridge(String server, String secret, String device, File homeDir) {
      String base = server == null ? "" : server.trim();
      while (base.endsWith("/")) {
        base = base.substring(0, base.length() - 1);
      }
      this.server = base;
      this.statusFile = new File(homeDir, "lumina_remote_status.json");
      String wsBase;
      if (base.startsWith("https://")) {
        wsBase = "wss://" + base.substring(8);
      }
      else if (base.startsWith("http://")) {
        wsBase = "ws://" + base.substring(7);
      }
      else {
        wsBase = base;
      }
      this.wsUrl = wsBase + "/v1/ws/" + secret;
      this.device = device == null ? "Android" : device;
    }

    private synchronized void writeStatus(String state, String detail) {
      try {
        File parent = statusFile.getParentFile();
        if (parent != null && !parent.exists()) {
          parent.mkdirs();
        }
        Map<String, Object> info = new LinkedHashMap<>();
        info.put("state", state);
        info.put("detail", detail == null ? "" : detail);
        info.put("server", server);
        info.put("device", device);
        info.put("updated", System.currentTimeMillis());
        String json = Json.stringify(info);
        File tmp = new File(statusFile.getParentFile(), statusFile.getName() + ".tmp");
        try (FileOutputStream out = new FileOutputStream(tmp)) {
          out.write(json.getBytes(StandardCharsets.UTF_8));
          out.flush();
        }
        try {
          Files.move(tmp.toPath(), statusFile.toPath(), StandardCopyOption.REPLACE_EXISTING, StandardCopyOption.ATOMIC_MOVE);
        }
        catch (Exception ex) {
          Files.move(tmp.toPath(), statusFile.toPath(), StandardCopyOption.REPLACE_EXISTING);
        }
      }
      catch (Exception ex) {
        Log.w(TAG, "AI status write failed: " + ex.getMessage());
      }
    }

    void start() {
      if (running) {
        return;
      }
      running = true;
      writeStatus("connecting", "Iniciando conexión...");
      connector = new Thread(this::connectLoop, "BlenderAI-connect");
      connector.setDaemon(true);
      connector.start();
      keepAlive.scheduleAtFixedRate(() -> {
        SimpleWebSocket ws = socket;
        if (ws != null && ws.isOpen()) {
          try {
            ws.sendText("ping");
          }
          catch (Exception ignored) {
          }
        }
      }, 20, 20, TimeUnit.SECONDS);
      Log.i(TAG, "AI bridge starting (worker relay WebSocket)");
    }

    void stop() {
      running = false;
      SimpleWebSocket ws = socket;
      socket = null;
      if (ws != null) {
        ws.close();
      }
      if (connector != null) {
        connector.interrupt();
      }
      keepAlive.shutdownNow();
      calls.shutdownNow();
      writeStatus("disconnected", "IA remota apagada");
    }

    private void connectLoop() {
      int attempt = 0;
      while (running) {
        SimpleWebSocket ws = null;
        try {
          ws = new SimpleWebSocket(wsUrl, new SimpleWebSocket.Listener() {
            @Override
            public void onMessage(SimpleWebSocket s, String text) {
              handleMessage(s, text);
            }

            @Override
            public void onClosed(SimpleWebSocket s, String reason) {
              Log.w(TAG, "AI websocket closed: " + reason);
            }
          });
          ws.connect();
          socket = ws;
          attempt = 0;
          Log.i(TAG, "AI worker connected");
          Map<String, Object> hello = new LinkedHashMap<>();
          hello.put("t", "hello");
          hello.put("app", "Blender Android");
          hello.put("ver", VERSION);
          hello.put("device", device);
          ws.sendText(Json.stringify(hello));
          Log.i(TAG, "AI worker connected");
          writeStatus("connected", "Relay Cloudflare activo");
          ws.readLoop();
        }
        catch (Exception ex) {
          if (running) {
            Log.w(TAG, "AI connection error: " + ex.getMessage());
            writeStatus("connecting", "Reintentando conexión...");
          }
        }
        finally {
          if (socket == ws) {
            socket = null;
          }
          if (ws != null) {
            ws.close();
          }
          if (running) {
            writeStatus("connecting", "Conexión interrumpida, reconectando...");
          }
        }
        if (!running) {
          writeStatus("disconnected", "IA remota apagada");
          break;
        }
        long delay = Math.min(30000L, 1000L << Math.min(5, attempt++));
        try {
          Thread.sleep(delay);
        }
        catch (InterruptedException e) {
          if (!running) {
            break;
          }
        }
      }
    }

    private void handleMessage(SimpleWebSocket ws, String text) {
      if ("pong".equals(text)) {
        return;
      }
      Map<String, Object> msg;
      try {
        Object parsed = Json.parse(text);
        if (!(parsed instanceof Map)) {
          return;
        }
        msg = asMap(parsed);
      }
      catch (Exception ex) {
        Log.w(TAG, "AI bad message: " + ex.getMessage());
        return;
      }
      if (!"call".equals(msg.get("t"))) {
        return;
      }
      final String id = str(msg.get("id"));
      final String tool = str(msg.get("tool"));
      final Map<String, Object> args = msg.get("args") instanceof Map ? asMap(msg.get("args")) : new LinkedHashMap<>();
      calls.execute(() -> {
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("t", "res");
        out.put("id", id);
        try {
          Map<String, Object> r = callPython(id, tool, args);
          out.put("content", r.get("content"));
          if (Boolean.TRUE.equals(r.get("isError"))) {
            out.put("isError", Boolean.TRUE);
          }
        }
        catch (Exception ex) {
          Log.w(TAG, "AI tool failed (" + tool + "): " + ex.getMessage());
          out.put("content", errorContent(ex.getMessage() == null ? ex.toString() : ex.getMessage()));
          out.put("isError", Boolean.TRUE);
        }
        try {
          ws.sendText(Json.stringify(out));
        }
        catch (Exception ex) {
          Log.w(TAG, "AI response send failed: " + ex.getMessage());
        }
      });
    }

    private static List<Object> errorContent(String message) {
      List<Object> content = new ArrayList<>();
      Map<String, Object> block = new LinkedHashMap<>();
      block.put("type", "text");
      block.put("text", "Error: " + message);
      content.add(block);
      return content;
    }

    private Map<String, Object> callPython(String id, String tool, Map<String, Object> args) throws Exception {
      Exception last = null;
      Socket s = null;
      for (int i = 0; i < 60; i++) {
        try {
          Socket candidate = new Socket();
          candidate.connect(new InetSocketAddress("127.0.0.1", AI_LOCAL_PORT), 800);
          s = candidate;
          break;
        }
        catch (Exception ex) {
          last = ex;
          Thread.sleep(500);
        }
      }
      if (s == null) {
        throw new IOException("Blender Python bridge not ready yet ("
            + (last == null ? "connect failed" : last.getMessage())
            + "); keep Blender open and retry");
      }
      try {
        s.setSoTimeout(180000);
        Map<String, Object> req = new LinkedHashMap<>();
        req.put("id", id);
        req.put("tool", tool);
        req.put("args", args);
        OutputStream out = s.getOutputStream();
        out.write((Json.stringify(req) + "\n").getBytes(StandardCharsets.UTF_8));
        out.flush();
        BufferedReader reader = new BufferedReader(new InputStreamReader(s.getInputStream(), StandardCharsets.UTF_8));
        String line = reader.readLine();
        if (line == null) {
          throw new IOException("empty response from Blender bridge");
        }
        Object parsed = Json.parse(line);
        if (!(parsed instanceof Map)) {
          throw new IOException("bad response from Blender bridge");
        }
        return asMap(parsed);
      }
      finally {
        try {
          s.close();
        }
        catch (Exception ignored) {
        }
      }
    }
  }

  /** Minimal RFC 6455 WebSocket client over TLS (no OkHttp dependency). */
  private static final class SimpleWebSocket {
    interface Listener {
      void onMessage(SimpleWebSocket ws, String text);
      void onClosed(SimpleWebSocket ws, String reason);
    }

    private final String host;
    private final int port;
    private final String path;
    private final boolean secure;
    private final Listener listener;
    private final SecureRandom random = new SecureRandom();
    private Socket socket;
    private InputStream in;
    private OutputStream out;
    private volatile boolean open;

    SimpleWebSocket(String url, Listener listener) throws Exception {
      URI u = new URI(url);
      String scheme = u.getScheme() == null ? "" : u.getScheme().toLowerCase();
      this.secure = scheme.equals("wss") || scheme.equals("https");
      this.host = u.getHost();
      if (this.host == null) {
        throw new IllegalArgumentException("bad WebSocket URL");
      }
      this.port = u.getPort() > 0 ? u.getPort() : (secure ? 443 : 80);
      String p = u.getRawPath();
      if (p == null || p.isEmpty()) {
        p = "/";
      }
      if (u.getRawQuery() != null) {
        p += "?" + u.getRawQuery();
      }
      this.path = p;
      this.listener = listener;
    }

    boolean isOpen() {
      return open;
    }

    void connect() throws Exception {
      Socket raw = new Socket();
      raw.connect(new InetSocketAddress(host, port), 15000);
      raw.setTcpNoDelay(true);
      raw.setKeepAlive(true);
      if (secure) {
        SSLSocket ssl = (SSLSocket) ((SSLSocketFactory) SSLSocketFactory.getDefault()).createSocket(raw, host, port, true);
        SSLParameters params = ssl.getSSLParameters();
        params.setEndpointIdentificationAlgorithm("HTTPS");
        try {
          params.setServerNames(Collections.singletonList(new SNIHostName(host)));
        }
        catch (Exception ignored) {
        }
        ssl.setSSLParameters(params);
        ssl.setSoTimeout(15000);
        ssl.startHandshake();
        socket = ssl;
      }
      else {
        socket = raw;
      }
      in = socket.getInputStream();
      out = socket.getOutputStream();
      byte[] nonce = new byte[16];
      random.nextBytes(nonce);
      String key = Base64.getEncoder().encodeToString(nonce);
      String hostHeader = host + ((port == 443 || port == 80) ? "" : ":" + port);
      String req = "GET " + path + " HTTP/1.1\r\n"
          + "Host: " + hostHeader + "\r\n"
          + "Upgrade: websocket\r\n"
          + "Connection: Upgrade\r\n"
          + "Sec-WebSocket-Key: " + key + "\r\n"
          + "Sec-WebSocket-Version: 13\r\n"
          + "User-Agent: BlenderAndroid/" + VERSION + "\r\n\r\n";
      out.write(req.getBytes(StandardCharsets.ISO_8859_1));
      out.flush();
      String status = readHttpLine();
      if (status == null || !status.contains(" 101")) {
        throw new IOException("WebSocket handshake failed: " + status);
      }
      String accept = null;
      String line;
      while ((line = readHttpLine()) != null && !line.isEmpty()) {
        int idx = line.indexOf(':');
        if (idx > 0 && line.substring(0, idx).trim().equalsIgnoreCase("Sec-WebSocket-Accept")) {
          accept = line.substring(idx + 1).trim();
        }
      }
      try {
        String expected = Base64.getEncoder().encodeToString(MessageDigest.getInstance("SHA-1")
            .digest((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").getBytes(StandardCharsets.ISO_8859_1)));
        if (accept != null && !accept.equals(expected)) {
          throw new IOException("bad WebSocket accept");
        }
      }
      catch (java.security.NoSuchAlgorithmException ignored) {
      }
      socket.setSoTimeout(0);
      open = true;
    }

    private String readHttpLine() throws IOException {
      ByteArrayOutputStream buf = new ByteArrayOutputStream();
      while (true) {
        int c = in.read();
        if (c < 0) {
          return buf.size() == 0 ? null : new String(buf.toByteArray(), StandardCharsets.ISO_8859_1);
        }
        if (c == '\n') {
          break;
        }
        if (c != '\r') {
          buf.write(c);
        }
      }
      return new String(buf.toByteArray(), StandardCharsets.ISO_8859_1);
    }

    private static void readFully(InputStream in, byte[] buf) throws IOException {
      int off = 0;
      while (off < buf.length) {
        int n = in.read(buf, off, buf.length - off);
        if (n < 0) {
          throw new IOException("WebSocket stream ended");
        }
        off += n;
      }
    }

    void readLoop() throws Exception {
      ByteArrayOutputStream fragments = null;
      while (open) {
        int b0 = in.read();
        if (b0 < 0) {
          break;
        }
        int b1 = in.read();
        if (b1 < 0) {
          break;
        }
        boolean fin = (b0 & 0x80) != 0;
        int opcode = b0 & 0x0F;
        boolean masked = (b1 & 0x80) != 0;
        long len = b1 & 0x7F;
        if (len == 126) {
          int hi = in.read();
          int lo = in.read();
          if (hi < 0 || lo < 0) {
            break;
          }
          len = ((hi & 0xFF) << 8) | (lo & 0xFF);
        }
        else if (len == 127) {
          len = 0;
          for (int i = 0; i < 8; i++) {
            int b = in.read();
            if (b < 0) {
              throw new IOException("WebSocket stream ended");
            }
            len = (len << 8) | (b & 0xFF);
          }
        }
        if (len < 0 || len > 8_000_000L) {
          throw new IOException("WebSocket frame too large: " + len);
        }
        byte[] mask = null;
        if (masked) {
          mask = new byte[4];
          readFully(in, mask);
        }
        byte[] payload = new byte[(int) len];
        readFully(in, payload);
        if (masked) {
          for (int i = 0; i < payload.length; i++) {
            payload[i] ^= mask[i & 3];
          }
        }
        if (opcode == 0x8) {
          close();
          return;
        }
        else if (opcode == 0x9) {
          sendFrame(0xA, payload);
        }
        else if (opcode == 0xA) {
          /* pong */
        }
        else if (opcode == 0x1) {
          fragments = new ByteArrayOutputStream();
          fragments.write(payload);
          if (fin) {
            String text = new String(fragments.toByteArray(), StandardCharsets.UTF_8);
            fragments = null;
            listener.onMessage(this, text);
          }
        }
        else if (opcode == 0x0) {
          if (fragments != null) {
            fragments.write(payload);
            if (fin) {
              String text = new String(fragments.toByteArray(), StandardCharsets.UTF_8);
              fragments = null;
              listener.onMessage(this, text);
            }
          }
        }
      }
      close();
    }

    void sendText(String text) throws IOException {
      if (!open) {
        throw new IOException("WebSocket not open");
      }
      sendFrame(0x1, text.getBytes(StandardCharsets.UTF_8));
    }

    private synchronized void sendFrame(int opcode, byte[] payload) throws IOException {
      if (out == null) {
        throw new IOException("WebSocket not connected");
      }
      ByteArrayOutputStream frame = new ByteArrayOutputStream(payload.length + 14);
      frame.write(0x80 | (opcode & 0x0F));
      int n = payload.length;
      if (n <= 125) {
        frame.write(0x80 | n);
      }
      else if (n <= 65535) {
        frame.write(0x80 | 126);
        frame.write((n >> 8) & 0xFF);
        frame.write(n & 0xFF);
      }
      else {
        frame.write(0x80 | 127);
        for (int i = 7; i >= 0; i--) {
          frame.write((int) (((long) n >> (8 * i)) & 0xFF));
        }
      }
      byte[] mask = new byte[4];
      random.nextBytes(mask);
      frame.write(mask, 0, 4);
      byte[] masked = new byte[payload.length];
      for (int i = 0; i < payload.length; i++) {
        masked[i] = (byte) (payload[i] ^ mask[i & 3]);
      }
      frame.write(masked, 0, masked.length);
      out.write(frame.toByteArray());
      out.flush();
    }

    void close() {
      boolean wasOpen = open;
      open = false;
      if (wasOpen && out != null) {
        try {
          sendFrame(0x8, new byte[0]);
        }
        catch (Exception ignored) {
        }
      }
      try {
        if (socket != null) {
          socket.close();
        }
      }
      catch (Exception ignored) {
      }
      socket = null;
      in = null;
      out = null;
    }
  }

  /** Tiny JSON parser/writer (no external dependencies: the APK compiles one Java file). */
  private static final class Json {
    static Object parse(String text) {
      Parser p = new Parser(text);
      Object value = p.value();
      p.ws();
      if (p.pos != text.length()) {
        throw new IllegalArgumentException("trailing data in JSON at " + p.pos);
      }
      return value;
    }

    static String stringify(Object value) {
      StringBuilder sb = new StringBuilder();
      write(sb, value);
      return sb.toString();
    }

    private static void write(StringBuilder sb, Object v) {
      if (v == null) {
        sb.append("null");
      }
      else if (v instanceof String) {
        quote(sb, (String) v);
      }
      else if (v instanceof Boolean || v instanceof Number) {
        sb.append(v.toString());
      }
      else if (v instanceof Map) {
        sb.append('{');
        boolean first = true;
        for (Map.Entry<?, ?> e : ((Map<?, ?>) v).entrySet()) {
          if (!first) {
            sb.append(',');
          }
          first = false;
          quote(sb, String.valueOf(e.getKey()));
          sb.append(':');
          write(sb, e.getValue());
        }
        sb.append('}');
      }
      else if (v instanceof Iterable) {
        sb.append('[');
        boolean first = true;
        for (Object item : (Iterable<?>) v) {
          if (!first) {
            sb.append(',');
          }
          first = false;
          write(sb, item);
        }
        sb.append(']');
      }
      else if (v.getClass().isArray()) {
        sb.append('[');
        int n = java.lang.reflect.Array.getLength(v);
        for (int i = 0; i < n; i++) {
          if (i > 0) {
            sb.append(',');
          }
          write(sb, java.lang.reflect.Array.get(v, i));
        }
        sb.append(']');
      }
      else {
        quote(sb, String.valueOf(v));
      }
    }

    private static void quote(StringBuilder sb, String s) {
      sb.append('"');
      for (int i = 0; i < s.length(); i++) {
        char c = s.charAt(i);
        switch (c) {
          case '"': sb.append("\\\""); break;
          case '\\': sb.append("\\\\"); break;
          case '\n': sb.append("\\n"); break;
          case '\r': sb.append("\\r"); break;
          case '\t': sb.append("\\t"); break;
          case '\b': sb.append("\\b"); break;
          case '\f': sb.append("\\f"); break;
          default:
            if (c < 0x20) {
              sb.append(String.format("\\u%04x", (int) c));
            }
            else {
              sb.append(c);
            }
        }
      }
      sb.append('"');
    }

    private static final class Parser {
      final String s;
      int pos;

      Parser(String s) {
        this.s = s;
      }

      void ws() {
        while (pos < s.length()) {
          char c = s.charAt(pos);
          if (c == ' ' || c == '\t' || c == '\n' || c == '\r') {
            pos++;
          }
          else {
            break;
          }
        }
      }

      Object value() {
        ws();
        if (pos >= s.length()) {
          throw new IllegalArgumentException("unexpected end of JSON");
        }
        char c = s.charAt(pos);
        if (c == '{') {
          return object();
        }
        if (c == '[') {
          return array();
        }
        if (c == '"') {
          return string();
        }
        if (c == 't') {
          expect("true");
          return Boolean.TRUE;
        }
        if (c == 'f') {
          expect("false");
          return Boolean.FALSE;
        }
        if (c == 'n') {
          expect("null");
          return null;
        }
        return number();
      }

      void expect(String word) {
        if (!s.startsWith(word, pos)) {
          throw new IllegalArgumentException("bad JSON literal at " + pos);
        }
        pos += word.length();
      }

      Map<String, Object> object() {
        Map<String, Object> map = new LinkedHashMap<>();
        pos++;
        ws();
        if (pos < s.length() && s.charAt(pos) == '}') {
          pos++;
          return map;
        }
        while (true) {
          ws();
          if (pos >= s.length() || s.charAt(pos) != '"') {
            throw new IllegalArgumentException("expected JSON key at " + pos);
          }
          String key = string();
          ws();
          if (pos >= s.length() || s.charAt(pos) != ':') {
            throw new IllegalArgumentException("expected ':' at " + pos);
          }
          pos++;
          map.put(key, value());
          ws();
          if (pos >= s.length()) {
            throw new IllegalArgumentException("unterminated JSON object");
          }
          char c = s.charAt(pos++);
          if (c == '}') {
            return map;
          }
          if (c != ',') {
            throw new IllegalArgumentException("expected ',' or '}' at " + (pos - 1));
          }
        }
      }

      List<Object> array() {
        List<Object> list = new ArrayList<>();
        pos++;
        ws();
        if (pos < s.length() && s.charAt(pos) == ']') {
          pos++;
          return list;
        }
        while (true) {
          list.add(value());
          ws();
          if (pos >= s.length()) {
            throw new IllegalArgumentException("unterminated JSON array");
          }
          char c = s.charAt(pos++);
          if (c == ']') {
            return list;
          }
          if (c != ',') {
            throw new IllegalArgumentException("expected ',' or ']' at " + (pos - 1));
          }
        }
      }

      String string() {
        pos++;
        StringBuilder sb = new StringBuilder();
        while (pos < s.length()) {
          char c = s.charAt(pos++);
          if (c == '"') {
            return sb.toString();
          }
          if (c == '\\') {
            if (pos >= s.length()) {
              break;
            }
            char e = s.charAt(pos++);
            switch (e) {
              case '"': sb.append('"'); break;
              case '\\': sb.append('\\'); break;
              case '/': sb.append('/'); break;
              case 'b': sb.append('\b'); break;
              case 'f': sb.append('\f'); break;
              case 'n': sb.append('\n'); break;
              case 'r': sb.append('\r'); break;
              case 't': sb.append('\t'); break;
              case 'u':
                if (pos + 4 > s.length()) {
                  throw new IllegalArgumentException("bad \\u escape");
                }
                sb.append((char) Integer.parseInt(s.substring(pos, pos + 4), 16));
                pos += 4;
                break;
              default:
                throw new IllegalArgumentException("bad JSON escape \\" + e);
            }
          }
          else {
            sb.append(c);
          }
        }
        throw new IllegalArgumentException("unterminated JSON string");
      }

      Object number() {
        int start = pos;
        boolean floating = false;
        while (pos < s.length()) {
          char c = s.charAt(pos);
          if ((c >= '0' && c <= '9') || c == '-' || c == '+') {
            pos++;
          }
          else if (c == '.' || c == 'e' || c == 'E') {
            floating = true;
            pos++;
          }
          else {
            break;
          }
        }
        if (start == pos) {
          throw new IllegalArgumentException("bad JSON value at " + start);
        }
        String num = s.substring(start, pos);
        try {
          if (!floating) {
            return Long.valueOf(num);
          }
        }
        catch (NumberFormatException ignored) {
        }
        return Double.valueOf(num);
      }
    }
  }
}
