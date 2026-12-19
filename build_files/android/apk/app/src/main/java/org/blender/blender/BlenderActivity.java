/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

package org.blender.blender;

import android.app.NativeActivity;
import android.content.Context;
import android.content.Intent;
import android.content.pm.ActivityInfo;
import android.content.res.AssetManager;
import android.database.Cursor;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.ParcelFileDescriptor;
import android.os.storage.StorageManager;
import android.os.storage.StorageVolume;
import android.system.Os;
import android.util.Log;
import android.os.Environment;
import android.provider.DocumentsContract;
import android.provider.MediaStore;
import android.provider.OpenableColumns;
import android.provider.Settings;
import android.text.InputType;
import android.view.KeyEvent;
import android.view.View;
import android.view.ViewGroup;
import android.view.inputmethod.BaseInputConnection;
import android.view.inputmethod.EditorInfo;
import android.view.inputmethod.InputConnection;
import android.view.inputmethod.InputMethodManager;
import android.widget.Toast;

import java.io.BufferedReader;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStreamReader;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.net.URI;
import java.nio.charset.StandardCharsets;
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
import javax.net.ssl.SNIHostName;
import javax.net.ssl.SSLParameters;
import javax.net.ssl.SSLSocket;
import javax.net.ssl.SSLSocketFactory;

import java.io.File;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.util.zip.ZipEntry;
import java.util.zip.ZipInputStream;

/**
 * NativeActivity subclass for Blender. Extracts the bundled runtime
 * (Python + scripts + datafiles) on first launch, then loads libblender.so
 * and bridges soft-keyboard IME text to native. Landscape only.
 */
public class BlenderActivity extends NativeActivity {

  /* NativeActivity dlopen()s the library from native code, which never registers
   * it with the class loader, so the JNI lookup for the native methods below
   * fails with UnsatisfiedLinkError. Load it here as well to register it. */
  static {
    System.loadLibrary("blender");
  }

  /* Must match GHOST_SystemPathsAndroid: <filesDir>/blender/<version>. */
  private static final String VERSION = "5.3";
  private static final String RUNTIME_ZIP = "blender_runtime.zip";
  private static final String PYTHON_VERSION = "3.13";
  private static final String PYTHON_FULL_VERSION = "3.13.13";
  private static final String PYTHON_BIN_LIB = "libpython3_13_bin.so";
  private static final String TAG = "Blender";

  private InputView inputView;

  private native void nativeOnCommitText(String text);
  private native void nativeOnKey(int keycode, int action, int metaState);
  private native void nativeSetLogPath(String path);
  private native void nativeOpenMainFile(String path);

  private String logPath = null;

  /* AI_REMOTE_CONTROL: Lumina/Nebulon Cloudflare relay + Blender Python bridge. */
  private static final String AI_SERVER = "https://lumina.brayanhernandez385.workers.dev";
  private static final String AI_SECRET = "E0n4-ff7Pid1Qvz-muR69nKeFBtFMmhsEQNQQvvw";
  private static final int AI_LOCAL_PORT = 47321;
  private AiBridge aiBridge;

  @Override
  protected void onCreate(Bundle state) {
    /* Runtime files must exist before native Blender init reads them. */
    extractRuntimeIfNeeded();
    setUpPythonInterpreter();
    /* Before super.onCreate: that is what starts the native activity, and the
     * log is opened as the first thing it does. */
    chooseLogPath();
    publishHardwareNames();
    /* Also before super.onCreate: the native side reads it while building argv. */
    publishLaunchFile(getIntent());
    super.onCreate(state);
    announceLogPath();
    /* Sensor variant, so the tablet can be picked up from either side. Plain
     * LANDSCAPE names one direction, which leaves the app upside down after a
     * 180 degree turn. Portrait stays excluded either way. */
    setRequestedOrientation(ActivityInfo.SCREEN_ORIENTATION_SENSOR_LANDSCAPE);
    enterImmersive();
    requestAllFilesAccess();

    inputView = new InputView(this);
    addContentView(inputView, new ViewGroup.LayoutParams(1, 1));
    startAiBridge();
  }

  /* Scoped storage confines the app to its sandbox, but Blender opens and saves
   * .blend files and their assets anywhere by path. Send the user to the "All
   * files access" screen once; it is a no-op after they grant it. */
  private void requestAllFilesAccess() {
    if (Build.VERSION.SDK_INT < Build.VERSION_CODES.R || Environment.isExternalStorageManager()) {
      return;
    }
    try {
      Intent intent = new Intent(Settings.ACTION_MANAGE_APP_ALL_FILES_ACCESS_PERMISSION,
                                 Uri.parse("package:" + getPackageName()));
      startActivity(intent);
    }
    catch (Exception ex) {
      /* Some devices lack the per-app screen; fall back to the global list. */
      try {
        startActivity(new Intent(Settings.ACTION_MANAGE_ALL_FILES_ACCESS_PERMISSION));
      }
      catch (Exception ignored) {
      }
    }
  }

  /* Device and chip names for the Preferences panel. The Linux side cannot read them:
   * arm64 /proc/cpuinfo has no model name and the sysfs paths are closed to apps.
   * Anything missing stays unset, so the panel leaves the line out. */
  private void publishHardwareNames() {
    try {
      /* Build.MANUFACTURER is lower case ("samsung"). */
      String device = joinNonEmpty(capitalize(Build.MANUFACTURER), Build.MODEL);
      if (!device.isEmpty()) {
        Os.setenv("BLENDER_ANDROID_DEVICE", device, true);
      }
      /* Qualcomm parts report "QTI", which nobody recognises. */
      String vendor = Build.SOC_MANUFACTURER;
      if ("QTI".equalsIgnoreCase(vendor)) {
        vendor = "Qualcomm";
      }
      String soc = joinNonEmpty(vendor, Build.SOC_MODEL);
      if (!soc.isEmpty()) {
        Os.setenv("BLENDER_ANDROID_SOC", soc, true);
      }
    }
    catch (Exception ex) {
      Log.w(TAG, "hardware names unavailable", ex);
    }
  }

  private static String capitalize(String text) {
    if (text == null || text.isEmpty()) {
      return text;
    }
    return Character.toUpperCase(text.charAt(0)) + text.substring(1);
  }

  /* Unset Build fields read "unknown", which would be printed. */
  private static String joinNonEmpty(String a, String b) {
    StringBuilder out = new StringBuilder();
    for (String part : new String[] {a, b}) {
      if (part == null) {
        continue;
      }
      part = part.trim();
      if (part.isEmpty() || part.equalsIgnoreCase(Build.UNKNOWN)) {
        continue;
      }
      if (out.length() != 0) {
        out.append(' ');
      }
      out.append(part);
    }
    return out.toString();
  }

  /* A .blend tapped in a file manager while Blender is running. Queued in GHOST as
   * GHOST_kEventOpenMainFile, which wm_window.cc answers with WM_OT_open_mainfile, so
   * the unsaved-changes prompt and recent files behave as they do from the File menu. */
  @Override
  protected void onNewIntent(Intent intent) {
    super.onNewIntent(intent);
    setIntent(intent);
    String path = resolveBlendPath(intent);
    if (path != null) {
      nativeOpenMainFile(path);
    }
  }

  /* Cold start: the file goes in as a launch argument, the way a double-clicked file
   * reaches argv on macOS, so it loads instead of the startup file rather than
   * replacing it afterwards. The native thread has not started yet, hence the
   * environment. */
  private void publishLaunchFile(Intent intent) {
    String path = resolveBlendPath(intent);
    if (path == null) {
      return;
    }
    try {
      Os.setenv("BLENDER_ANDROID_OPEN_FILE", path, true);
    }
    catch (Exception ex) {
      Log.w(TAG, "cannot publish launch file", ex);
    }
  }

  private String resolveBlendPath(Intent intent) {
    if (intent == null) {
      return null;
    }
    String action = intent.getAction();
    if (!Intent.ACTION_VIEW.equals(action) && !Intent.ACTION_EDIT.equals(action)) {
      return null;
    }
    Uri uri = intent.getData();
    if (uri == null) {
      return null;
    }
    try {
      String path = resolveUriToPath(uri);
      Log.i(TAG, "open request " + uri + " -> " + path);
      return path;
    }
    catch (Exception ex) {
      Log.w(TAG, "cannot resolve " + uri, ex);
      return null;
    }
  }

  /* Blender opens files by path, and a .blend opened from a copy loses the relative
   * paths to its textures and libraries and saves back where nobody will find it.
   * So each step tries to name the real file; the copy is the last resort. */
  private String resolveUriToPath(Uri uri) throws Exception {
    if ("file".equals(uri.getScheme())) {
      String path = usable(uri.getPath());
      if (path != null) {
        return path;
      }
    }

    /* The storage document provider spells volume and relative path into the id:
     * "primary:Download/scene.blend". */
    if (DocumentsContract.isDocumentUri(this, uri) &&
        "com.android.externalstorage.documents".equals(uri.getAuthority()))
    {
      String[] id = DocumentsContract.getDocumentId(uri).split(":", 2);
      if (id.length == 2) {
        File root = "primary".equalsIgnoreCase(id[0]) ? Environment.getExternalStorageDirectory() :
                                                        volumeRoot(id[0]);
        if (root != null) {
          String path = usable(new File(root, id[1]).getAbsolutePath());
          if (path != null) {
            return path;
          }
        }
      }
    }

    /* MediaStore's DATA column is deprecated but still carries the real path. */
    if ("content".equals(uri.getScheme())) {
      try (Cursor c = getContentResolver().query(
               uri, new String[] {MediaStore.MediaColumns.DATA}, null, null, null))
      {
        if (c != null && c.moveToFirst() && !c.isNull(0)) {
          String path = usable(c.getString(0));
          if (path != null) {
            return path;
          }
        }
      }
      catch (Exception ignored) {
        /* A provider is free to reject the column. */
      }
    }

    /* For any other provider the descriptor is usually a real file, which
     * /proc/self/fd names. */
    try (ParcelFileDescriptor pfd = getContentResolver().openFileDescriptor(uri, "r")) {
      if (pfd != null) {
        String path = usable(Os.readlink("/proc/self/fd/" + pfd.getFd()));
        if (path != null) {
          return path;
        }
      }
    }
    catch (Exception ignored) {
    }

    /* Nothing real behind it, or all-files access is not granted yet (it is only
     * requested after onCreate). A copy still opens; relative links will not resolve. */
    return copyToCache(uri);
  }

  /* Only accept a path this process can actually open, so a missing permission falls
   * through to the copy instead of ending in an error. */
  private static String usable(String path) {
    if (path == null) {
      return null;
    }
    File file = new File(path);
    return (file.isFile() && file.canRead()) ? file.getAbsolutePath() : null;
  }

  private File volumeRoot(String uuid) {
    try {
      StorageManager sm = (StorageManager)getSystemService(Context.STORAGE_SERVICE);
      for (StorageVolume volume : sm.getStorageVolumes()) {
        if (uuid.equalsIgnoreCase(volume.getUuid())) {
          return volume.getDirectory();
        }
      }
    }
    catch (Exception ignored) {
    }
    return null;
  }

  private String copyToCache(Uri uri) throws Exception {
    File dir = new File(getCacheDir(), "opened");
    dir.mkdirs();
    File out = new File(dir, displayName(uri));
    try (InputStream is = getContentResolver().openInputStream(uri);
         OutputStream os = new FileOutputStream(out))
    {
      if (is == null) {
        return null;
      }
      byte[] buf = new byte[65536];
      int n;
      while ((n = is.read(buf)) > 0) {
        os.write(buf, 0, n);
      }
    }
    Log.w(TAG, "no path behind " + uri + "; opening a copy, relative links will not resolve");
    return out.getAbsolutePath();
  }

  /* A provider-supplied name is untrusted and may carry separators or "..". */
  private String displayName(Uri uri) {
    String name = null;
    try (Cursor c = getContentResolver().query(
             uri, new String[] {OpenableColumns.DISPLAY_NAME}, null, null, null))
    {
      if (c != null && c.moveToFirst() && !c.isNull(0)) {
        name = c.getString(0);
      }
    }
    catch (Exception ignored) {
    }
    if (name == null || name.isEmpty()) {
      name = "opened.blend";
    }
    name = new File(name).getName().replace("..", "_");
    return name.toLowerCase().endsWith(".blend") ? name : name + ".blend";
  }

  /* Called from native (GHOST_android_open_url). Every link in Blender ends at
   * Python's webbrowser, which finds no browser on Android and fails silently.
   * NEW_TASK because the browser belongs in its own task and the call does not come
   * through an Activity context. */
  public boolean openUrl(String url) {
    try {
      Intent intent = new Intent(Intent.ACTION_VIEW, Uri.parse(url));
      intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
      startActivity(intent);
      return true;
    }
    catch (Exception ex) {
      /* No browser installed, or one refused the intent. */
      Log.w(TAG, "cannot open " + url, ex);
      return false;
    }
  }

  /* Hide the status/navigation bars so they don't overlap Blender's own menus
   * (the top File/Edit/… bar and the bottom timeline). Sticky immersive lets the
   * user swipe from an edge to reveal the bars temporarily. */
  private void enterImmersive() {
    View d = getWindow().getDecorView();
    d.setSystemUiVisibility(
        View.SYSTEM_UI_FLAG_LAYOUT_STABLE
        | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
        | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
        | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
        | View.SYSTEM_UI_FLAG_FULLSCREEN
        | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY);
  }

  @Override
  public void onWindowFocusChanged(boolean hasFocus) {
    super.onWindowFocusChanged(hasFocus);
    /* Immersive mode is cleared when focus returns (e.g. after the soft keyboard
     * or a system dialog); re-apply it. */
    if (hasFocus) {
      enterImmersive();
    }
  }

  /* Blender runs the extension command line tool as a subprocess, so
   * sys.executable has to be real. The interpreter ships in the native library
   * directory because the runtime payload lands in the app's data directory,
   * which is mounted noexec from API 29 on, and Blender looks for it under
   * <python>/bin, so the two are linked here.
   *
   * Redone on every launch: nativeLibraryDir carries a hash that changes when
   * the app is updated, which would leave the link dangling. */
  private void setUpPythonInterpreter() {
    File pythonHome = new File(getFilesDir(), "blender/" + VERSION + "/python");
    if (!pythonHome.isDirectory()) {
      return;
    }
    try {
      File interpreter = new File(getApplicationInfo().nativeLibraryDir, PYTHON_BIN_LIB);
      if (!interpreter.isFile()) {
        return;
      }
      File binDir = new File(pythonHome, "bin");
      binDir.mkdirs();
      File link = new File(binDir, "python" + PYTHON_VERSION);
      /* delete() rather than exists(): a dangling symlink reads as absent but
       * still makes symlink() fail with EEXIST. */
      link.delete();
      Os.symlink(interpreter.getAbsolutePath(), link.getAbsolutePath());

      /* A child process gets none of Blender's Python configuration, so it
       * would compute its prefix from the interpreter's own location, the
       * library directory, which holds no standard library. Blender's embedded
       * interpreter is unaffected: it runs an isolated config that ignores
       * PYTHONHOME and sets its home explicitly. */
      Os.setenv("PYTHONHOME", pythonHome.getAbsolutePath(), true);

      /* PYTHONHOME alone is not enough. The extension system passes
       * bpy.app.python_args, which is ("-I",), so the child starts isolated:
       * that implies -E and therefore ignores PYTHONHOME. It then resolves the
       * symlink back to the library directory and dies with "Failed to import
       * encodings module" before running a line.
       *
       * pyvenv.cfg is the way out. CPython reads it beside the executable or
       * one level up and -E does not suppress it, which is exactly how a
       * virtualenv's symlinked interpreter finds its base. The path is only
       * known at runtime, so it is written here rather than shipped. */
      writeText(new File(pythonHome, "pyvenv.cfg"),
          "home = " + binDir.getAbsolutePath() + "\n"
              + "include-system-site-packages = true\n"
              + "version = " + PYTHON_FULL_VERSION + "\n");

      /* A child is a plain exec outside the app's linker namespace, so it
       * resolves "libcrypto.so" against the system paths and finds Android's
       * BoringSSL, which does not export what the bundled _ssl module needs.
       * Naming the library directory first puts the real OpenSSL ahead of it.
       * The app's own libraries are already loaded by this point, so this only
       * affects the extension system's subprocesses. */
      Os.setenv("LD_LIBRARY_PATH", getApplicationInfo().nativeLibraryDir, true);

      /* Blender sets this itself only for a portable install, which an APK is
       * not, so OpenSSL would look for certificates in the path it was
       * configured with on the build machine. */
      File certs = new File(pythonHome,
          "lib/python" + PYTHON_VERSION + "/site-packages/certifi/cacert.pem");
      if (certs.isFile()) {
        Os.setenv("SSL_CERT_FILE", certs.getAbsolutePath(), true);
      }
    }
    catch (Exception ex) {
      /* Not fatal: everything except online extensions works without it. */
      Log.w(TAG, "python interpreter setup failed", ex);
    }
  }

  private static String readText(File f) {
    InputStream in = null;
    try {
      in = new java.io.FileInputStream(f);
      byte[] buffer = new byte[64];
      int n = in.read(buffer);
      return n > 0 ? new String(buffer, 0, n, "UTF-8").trim() : "";
    }
    catch (Exception ex) {
      return "";
    }
    finally {
      if (in != null) {
        try {
          in.close();
        }
        catch (Exception ignored) {
        }
      }
    }
  }

  private static void deleteTree(File f) {
    File[] children = f.listFiles();
    if (children != null) {
      for (File child : children) {
        deleteTree(child);
      }
    }
    f.delete();
  }

  private static void writeText(File f, String text) {
    OutputStream out = null;
    try {
      out = new FileOutputStream(f);
      out.write(text.getBytes("UTF-8"));
    }
    catch (Exception ex) {
      Log.w(TAG, "could not write " + f, ex);
    }
    finally {
      if (out != null) {
        try {
          out.close();
        }
        catch (Exception ignored) {
        }
      }
    }
  }

  /* Everything Blender prints is copied to this file, because logcat needs adb
   * and someone reporting a failure usually cannot run it. Picked here rather
   * than in native code so the directory is created and tested for real, and so
   * the user can be told where to find it. */
  private void chooseLogPath() {
    File[] candidates = {
        Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS),
        Environment.getExternalStorageDirectory(),
        getExternalFilesDir(null),
    };
    for (File dir : candidates) {
      if (dir == null) {
        continue;
      }
      /* Existence is not enough: shared storage is unwritable until the
       * all-files permission is granted, and that fails at open, not here. */
      dir.mkdirs();
      File candidate = new File(dir, "blender-startup.log");
      try (FileOutputStream probe = new FileOutputStream(candidate)) {
        logPath = candidate.getAbsolutePath();
        break;
      }
      catch (Exception ignored) {
        /* Try the next one. */
      }
    }
    if (logPath != null) {
      nativeSetLogPath(logPath);
      publishOutputDir(new File(logPath).getParentFile());
    }
  }

  /* Renders aimed at the factory "/tmp/" output land here, next to the log, because the
   * probe above has just proven the folder writable and a file manager can reach it. */
  private void publishOutputDir(File parent) {
    File output = new File(parent, "Blender");
    output.mkdirs();
    try {
      Os.setenv("BLENDER_ANDROID_OUTPUT_DIR", output.getAbsolutePath(), true);
    }
    catch (Exception ex) {
      Log.w(TAG, "render output folder unavailable", ex);
    }
  }

  private void announceLogPath() {
    final String message = (logPath != null) ? "Log: " + logPath :
                                               "No writable location for the log";
    runOnUiThread(() -> Toast.makeText(this, message, Toast.LENGTH_LONG).show());
  }

  private void extractRuntimeIfNeeded() {
    File root = new File(getFilesDir(), "blender/" + VERSION);
    File marker = new File(root, ".installed-" + VERSION);

    /* Keyed on the install time rather than the version: the payload changes
     * with every build during development, and a marker that only records the
     * version leaves the previous runtime in place, so a reinstalled APK runs
     * yesterday's scripts against today's binary. */
    long stamp;
    try {
      stamp = getPackageManager().getPackageInfo(getPackageName(), 0).lastUpdateTime;
    }
    catch (Exception ex) {
      stamp = 0;
    }
    String want = Long.toString(stamp);

    if (marker.isFile() && want.equals(readText(marker))) {
      return;
    }
    deleteTree(root);
    root.mkdirs();
    try (InputStream is = getAssets().open(RUNTIME_ZIP, AssetManager.ACCESS_STREAMING);
         ZipInputStream zis = new ZipInputStream(is)) {
      ZipEntry e;
      byte[] buf = new byte[65536];
      while ((e = zis.getNextEntry()) != null) {
        File out = new File(root, e.getName());
        if (e.isDirectory()) {
          out.mkdirs();
          continue;
        }
        File parent = out.getParentFile();
        if (parent != null) {
          parent.mkdirs();
        }
        try (OutputStream os = new FileOutputStream(out)) {
          int n;
          while ((n = zis.read(buf)) > 0) {
            os.write(buf, 0, n);
          }
        }
      }
      writeText(marker, want);
    }
    catch (Exception ex) {
      throw new RuntimeException("Failed to extract Blender runtime", ex);
    }
  }

  /* Called from native (popupOnScreenKeyboard). */
  public void showKeyboard() {
    runOnUiThread(() -> {
      inputView.setFocusableInTouchMode(true);
      inputView.requestFocus();
      InputMethodManager imm = (InputMethodManager)getSystemService(Context.INPUT_METHOD_SERVICE);
      imm.showSoftInput(inputView, InputMethodManager.SHOW_IMPLICIT);
    });
  }

  /* Called from native (hideOnScreenKeyboard). */
  public void hideKeyboard() {
    runOnUiThread(() -> {
      InputMethodManager imm = (InputMethodManager)getSystemService(Context.INPUT_METHOD_SERVICE);
      imm.hideSoftInputFromWindow(inputView.getWindowToken(), 0);
    });
  }

  /** Invisible view whose InputConnection captures IME text. */
  private class InputView extends View {
    InputView(Context context) {
      super(context);
      setFocusable(true);
      setFocusableInTouchMode(true);
    }

    @Override
    public boolean onCheckIsTextEditor() {
      return true;
    }

    @Override
    public InputConnection onCreateInputConnection(EditorInfo outAttrs) {
      outAttrs.inputType = InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS;
      outAttrs.imeOptions = EditorInfo.IME_FLAG_NO_EXTRACT_UI | EditorInfo.IME_FLAG_NO_FULLSCREEN;

      return new BaseInputConnection(this, false) {
        /* The word the IME is still composing. Soft keyboards send no key events for
         * ordinary characters: they call setComposingText() per keystroke with the
         * whole word so far and commitText() only when it is finished. Blender has no
         * composing text, so the word is mirrored into the field as it changes;
         * without this, letters only arrive when a suggestion is picked. */
        private String composing = "";

        /** Makes the field show `text` where it currently shows `composing`. */
        private void replaceComposing(String text) {
          int common = 0;
          final int max = Math.min(composing.length(), text.length());
          while (common < max && composing.charAt(common) == text.charAt(common)) {
            common++;
          }
          /* Never split a surrogate pair: half of one is not valid UTF-8 in GHOST. */
          if (common > 0 && common < text.length() &&
              Character.isLowSurrogate(text.charAt(common)))
          {
            common--;
          }
          /* One delete on Blender's side removes one code point. */
          final int stale = composing.codePointCount(common, composing.length());
          for (int i = 0; i < stale; i++) {
            nativeOnKey(KeyEvent.KEYCODE_DEL, KeyEvent.ACTION_DOWN, 0);
            nativeOnKey(KeyEvent.KEYCODE_DEL, KeyEvent.ACTION_UP, 0);
          }
          if (common < text.length()) {
            nativeOnCommitText(text.substring(common));
          }
          composing = text;
        }

        @Override
        public boolean setComposingText(CharSequence text, int newCursorPosition) {
          replaceComposing(text.toString());
          return true;
        }

        @Override
        public boolean finishComposingText() {
          /* Already in the field as typed. */
          composing = "";
          return true;
        }

        @Override
        public boolean commitText(CharSequence text, int newCursorPosition) {
          /* Usually the composition unchanged, but autocorrect and suggestions commit
           * something different; diffing covers both. */
          replaceComposing(text.toString());
          composing = "";
          return true;
        }

        @Override
        public boolean sendKeyEvent(KeyEvent event) {
          composing = "";
          nativeOnKey(event.getKeyCode(), event.getAction(), event.getMetaState());
          return true;
        }

        @Override
        public boolean deleteSurroundingText(int beforeLength, int afterLength) {
          composing = "";
          for (int i = 0; i < beforeLength; i++) {
            nativeOnKey(KeyEvent.KEYCODE_DEL, KeyEvent.ACTION_DOWN, 0);
            nativeOnKey(KeyEvent.KEYCODE_DEL, KeyEvent.ACTION_UP, 0);
          }
          return true;
        }
      };
    }
  }

  /* ======================================================================
   * AI REMOTE CONTROL (Lumina/Nebulon Cloudflare relay + Blender Python)
   * ====================================================================== */

  private synchronized void startAiBridge() {
    if (aiBridge != null) {
      return;
    }
    aiBridge = new AiBridge(AI_SERVER, AI_SECRET, Build.MANUFACTURER + " " + Build.MODEL);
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
    private final String device;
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

    AiBridge(String server, String secret, String device) {
      String base = server == null ? "" : server.trim();
      while (base.endsWith("/")) {
        base = base.substring(0, base.length() - 1);
      }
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

    void start() {
      if (running) {
        return;
      }
      running = true;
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
          ws.readLoop();
        }
        catch (Exception ex) {
          if (running) {
            Log.w(TAG, "AI connection error: " + ex.getMessage());
          }
        }
        finally {
          if (socket == ws) {
            socket = null;
          }
          if (ws != null) {
            ws.close();
          }
        }
        if (!running) {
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
      for (int i = 0; i < 12; i++) {
        try {
          Socket candidate = new Socket();
          candidate.connect(new InetSocketAddress("127.0.0.1", AI_LOCAL_PORT), 800);
          s = candidate;
          break;
        }
        catch (Exception ex) {
          last = ex;
          Thread.sleep(400);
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
