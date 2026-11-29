import io.github.sushiericworkspace.sushiericdatamodel.database.host.PostgresRestoreHost;
import io.github.sushiericworkspace.sushiericdatamodel.database.host.PostgresRestoreSettingsCodec;
import io.github.sushiericworkspace.sushiericdatamodel.database.run.PostgresRestoreCodec;
import java.nio.file.Files;
import java.nio.file.Path;

/** 公開RestoreHostの同一sessionを保持する限定maintenance入口。媒体実行/adoptは受け付けない。 */
class PostgresAllocationSession {
    public static void main(String[] args) {
        try {
            if (args.length != 1) throw new IllegalArgumentException();
            var settings = PostgresRestoreSettingsCodec.INSTANCE.decode(Files.readAllBytes(Path.of(args[0])));
            try (var session = PostgresRestoreHost.Companion.approve(settings).open()) {
                System.out.write(PostgresRestoreCodec.INSTANCE.encodeReceipt(session.getReceipt()));
                System.out.write('\n');
                System.out.flush();
                if (System.out.checkError()) throw new java.io.IOException();
                // close以外の要求・EOF・媒体なしのadoptを成功として扱わない。
                byte[] close = System.in.readNBytes(6);
                if (!java.util.Arrays.equals(close, "close\n".getBytes(java.nio.charset.StandardCharsets.UTF_8)))
                    throw new IllegalArgumentException();
            }
        } catch (Exception failure) {
            System.exit(3);
        }
    }
}
