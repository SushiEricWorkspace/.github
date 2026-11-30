import io.github.sushiericworkspace.sushiericdatamodel.database.host.*;
import io.github.sushiericworkspace.sushiericdatamodel.database.run.*;
import java.nio.file.*;
import java.security.MessageDigest;
import java.util.UUID;
/** 採用後の公開writerによる新run/正常保存の限定fixture。Modの実受入を代替しない。 */
class PostgresRestoreWriterFixture {
    public static void main(String[] args) throws Exception {
        var s = PostgresOfflineLookupCodec.INSTANCE.decodeSettings(Files.readAllBytes(Path.of(args[0])));
        var host = PostgresWriterHost.Companion.approve(s);
        try (var game = host.beginGame(host.readStatus(), UUID.randomUUID())) {
            game.initializeAccount(UUID.randomUUID(), 7L);
            var raw = Files.readAllBytes(Path.of(s.getBinding().getWorldRoot()).resolve("level.dat"));
            var hash = java.util.HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(raw));
            var saved = game.completeSave(new PostgresGameSaveEvidence(game.prepareSave(),
                PostgresSaveCompletion.COMPLETE, PostgresSaveCompletion.COMPLETE, PostgresSaveCompletion.COMPLETE,hash,hash));
            System.out.write(PostgresRunCodec.INSTANCE.encode(saved.getState()));
        }
    }
}
