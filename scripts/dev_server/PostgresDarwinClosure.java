import com.google.gson.Gson;
import java.nio.ByteBuffer;
import java.nio.file.*;
import java.util.*;

/** 同じtarget loaderの固定JNAから自己dyldを観測する。Mod Inventoryは呼ばない。 */
public final class PostgresDarwinClosure {
    private final Object library;
    private final Class<?> functions, pointers, memory;
    private PostgresDarwinClosure(ClassLoader loader) throws Exception {
        Class<?> libraries = Class.forName("com.sun.jna.NativeLibrary", true, loader);
        library = libraries.getMethod("getInstance", String.class).invoke(null, "/usr/lib/libSystem.B.dylib");
        functions = Class.forName("com.sun.jna.Function", true, loader);
        pointers = Class.forName("com.sun.jna.Pointer", true, loader);
        memory = Class.forName("com.sun.jna.Memory", true, loader);
    }
    private Object call(String name, String method, Object... args) throws Exception {
        Object function = library.getClass().getMethod("getFunction", String.class).invoke(library, name);
        return functions.getMethod(method, Object[].class).invoke(function, (Object)args);
    }
    private long address(Object pointer) throws Exception {
        return (Long)pointers.getMethod("nativeValue", pointers).invoke(null, pointer);
    }
    private static String uuid(byte[] bytes) {
        ByteBuffer value = ByteBuffer.wrap(bytes);
        return new UUID(value.getLong(), value.getLong()).toString();
    }
    private Map<String, Object> point() throws Exception {
        byte[] id = new byte[16];
        if ((Integer)call("_dyld_get_shared_cache_uuid", "invokeInt", id) != 1)
            throw new IllegalStateException("cache UUIDがありません");
        String cache = uuid(id);
        List<Object> images = new ArrayList<>();
        int count = (Integer)call("_dyld_image_count", "invokeInt");
        if (count < 1 || count > 1024) throw new IllegalStateException("dyld件数が上限外です");
        Object size = memory.getConstructor(long.class).newInstance(8L);
        try {
            long base = address(call("_dyld_get_shared_cache_range", "invokePointer", size));
            long length = (Long)pointers.getMethod("getLong", long.class).invoke(size, 0L);
            if (base <= 0 || length <= 0) throw new IllegalStateException("cache範囲が不明です");
            for (int i = 0; i < count; i++) {
                Object header = call("_dyld_get_image_header", "invokePointer", i);
                Object name = call("_dyld_get_image_name", "invokePointer", i);
                String path = (String)pointers.getMethod("getString", long.class, String.class).invoke(name, 0L, "UTF-8");
                if ((Integer)call("_dyld_get_image_uuid", "invokeInt", header, id) != 1)
                    throw new IllegalStateException("image UUIDがありません");
                boolean cached = (Integer)call("_dyld_shared_cache_contains_path", "invokeInt", path) == 1;
                long mapped = address(header);
                if (cached != (mapped >= base && mapped - base < length))
                    throw new IllegalStateException("cache range/path不一致");
                images.add(Map.of("path", path, "imageUuid", uuid(id), "cached", cached));
            }
        } finally {
            memory.getMethod("close").invoke(size);
        }
        if ((Integer)call("_dyld_image_count", "invokeInt") != count)
            throw new IllegalStateException("dyld集合が変わりました");
        return Map.of("cacheUuid", cache, "images", images);
    }
    public static void record(ClassLoader loader) throws Exception {
        PostgresDarwinClosure api = new PostgresDarwinClosure(loader);
        Map<String, Object> first = api.point(), second = api.point();
        if (!first.equals(second)) throw new IllegalStateException("独立dyld二時点が不一致です");
        Files.writeString(Path.of(System.getProperty("sushieric.native.snapshot")), new Gson().toJson(second));
    }
}
