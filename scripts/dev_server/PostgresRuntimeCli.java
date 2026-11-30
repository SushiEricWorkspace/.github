import io.github.sushiericworkspace.sushiericdatamodel.database.host.*;
import io.github.sushiericworkspace.sushiericdatamodel.database.run.*;
import java.nio.file.*;
import java.util.UUID;

/** 非秘密bindingと正常記録の公開API観測。writer開始・編集・初期化は行わない。 */
class PostgresRuntimeCli {
    public static void main(String[] args) {
        try {
            byte[] raw = Files.readAllBytes(Path.of(args[1]));
            if (args[0].equals("lookup") && args.length == 3) {
                var s = PostgresNewGameCodec.INSTANCE.decodeSettings(raw);
                var binding = PostgresNewGameHost.Companion.approve(s).getBinding();
                // 同じ公開binding観測でshop実体を得る。prepare/initializeは呼ばない。
                var shop = new PostgresNewGameSettings(s.getFormat(), s.getConnectionReference(), s.getDeploymentUuid(),
                    s.getDatabaseUuid(), s.getWorldUuid(), s.getGeneration(), args[2], s.getOwnershipDirectory(),
                    s.getOperationId(), s.getRequestSha256(), s.getCapacityConfirmationSha256(), s.getOwnerRole(),
                    s.getConnection(), s.getSecretRoot(), s.getSecretFile());
                var identity = PostgresNewGameHost.Companion.approve(shop).getBinding().getWorldIdentity();
                var result = new PostgresOfflineLookupSettings(1, binding, new PostgresRunShopBinding(args[2], identity),
                    s.getOperationId(), s.getRequestSha256(), s.getCapacityConfirmationSha256(), s.getConnection(), s.getSecretRoot(), s.getSecretFile());
                System.out.write(PostgresOfflineLookupCodec.INSTANCE.encodeSettings(result));
            } else if ((args[0].equals("status") || args[0].equals("probe")) && args.length == 2) {
                var s = PostgresOfflineLookupCodec.INSTANCE.decodeSettings(raw);
                try (var lock = args[0].equals("probe") ? WorldOwnershipLock.Companion.acquire(
                        Path.of(s.getBinding().getOwnershipDirectory()), UUID.fromString(s.getBinding().getWorldUuid())) : null) {
                    var status = PostgresWriterHost.Companion.approve(s).readStatus();
                    System.out.write(PostgresRunCodec.INSTANCE.encode(status.getState()));
                }
            } else throw new IllegalArgumentException();
            System.out.flush();
            if (System.out.checkError()) throw new java.io.IOException();
        } catch (Exception failure) { System.exit(3); }
    }
}
