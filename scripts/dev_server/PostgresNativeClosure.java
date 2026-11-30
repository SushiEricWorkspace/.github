import net.fabricmc.api.EnvType;
import net.fabricmc.loader.impl.launch.knot.Knot;

/** 固定loader/JDK/JNAの独立native閉包を、Mの証拠を入力せずに観測する。 */
public final class PostgresNativeClosure {
    public static void main(String[] args) throws Exception {
        java.io.PrintStream signal = System.out;
        ClassLoader target = new Knot(EnvType.SERVER).init(new String[]{"nogui"});
        Thread.currentThread().setContextClassLoader(target);
        Class.forName("net.minecraft.SharedConstants", true, target).getMethod("createGameVersion").invoke(null);
        Class.forName("net.minecraft.util.crash.CrashReport", true, target).getMethod("initCrashReport").invoke(null);
        Class.forName("net.minecraft.Bootstrap", true, target).getMethod("initialize").invoke(null);
        Class.forName("net.minecraft.Bootstrap", true, target).getMethod("logMissing").invoke(null);
        Class.forName("net.minecraft.util.Util", true, target).getMethod("startTimerHack").invoke(null);
        Class<?> authentication = Class.forName("com.mojang.authlib.yggdrasil.YggdrasilAuthenticationService", true, target);
        Object service = authentication.getConstructor(java.net.Proxy.class).newInstance(java.net.Proxy.NO_PROXY);
        Object api = Class.forName("net.minecraft.util.ApiServices", true, target)
            .getMethod("create", authentication, java.io.File.class).invoke(null, service, new java.io.File("."));

        Class<?> identities = Class.forName("io.github.sushiericworkspace.sushiericdatamodel.database.run.WorldProcessIdentities", true, target);
        identities.getMethod("current").invoke(identities.getField("INSTANCE").get(null));
        java.nio.file.Files.getOwner(java.nio.file.Path.of("."), java.nio.file.LinkOption.NOFOLLOW_LINKS);
        try (var socket = java.nio.channels.SocketChannel.open()) { }
        if (System.getProperty("os.name").equals("Mac OS X")) {
            PostgresDarwinClosure.record(target);
        } else {
            java.nio.file.Files.getFileAttributeView(java.nio.file.Path.of("."),
                java.nio.file.attribute.AclFileAttributeView.class, java.nio.file.LinkOption.NOFOLLOW_LINKS).getAcl();

            Class<?> library = Class.forName("com.sun.jna.NativeLibrary", true, target);
            Object advapi = library.getMethod("getInstance", String.class).invoke(null, "advapi32");
            Object kernel = library.getMethod("getInstance", String.class).invoke(null, "kernel32");
            Object security = library.getMethod("getFunction", String.class).invoke(advapi, "GetNamedSecurityInfoW");
            Object free = library.getMethod("getFunction", String.class).invoke(kernel, "LocalFree");
            Class<?> reference = Class.forName("com.sun.jna.ptr.PointerByReference", true, target);
            Object descriptor = reference.getConstructor().newInstance();
            Object path = Class.forName("com.sun.jna.WString", true, target).getConstructor(String.class)
                .newInstance(java.nio.file.Path.of(".").toAbsolutePath().normalize().toString());
            try {
                int result = (Integer)security.getClass().getMethod("invokeInt", Object[].class)
                    .invoke(security, (Object)new Object[]{path, 1, 5, null, null, null, null, descriptor});
                if (result != 0) throw new IllegalStateException("独立private rootのACL読取に失敗しました");
            } finally {
                Object pointer = reference.getMethod("getValue").invoke(descriptor);
                if (pointer != null) free.getClass().getMethod("invokePointer", Object[].class)
                    .invoke(free, (Object)new Object[]{pointer});
            }
        }
        signal.println("POSTGRES_NATIVE_CLOSURE_READY");
        signal.flush();
        if (!"close".equals(new java.io.BufferedReader(new java.io.InputStreamReader(System.in)).readLine()))
            throw new IllegalArgumentException("正常終了要求が必要です");
        java.util.Objects.requireNonNull(api);
    }
}
