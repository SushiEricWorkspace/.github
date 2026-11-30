import io.github.sushiericworkspace.sushiericdatamodel.database.host.PostgresRestoreHost;
import io.github.sushiericworkspace.sushiericdatamodel.database.host.PostgresRestoreSettingsCodec;
import io.github.sushiericworkspace.sushiericdatamodel.database.run.PostgresRestoreCodec;
import java.nio.file.Files;
import java.nio.file.Path;

/** 公開RestoreHostの同一sessionを保持する限定maintenance入口。媒体実行はcallerへ残し、完了証拠のadoptだけを同じsessionへ渡す。 */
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
                var input = new java.io.BufferedReader(new java.io.InputStreamReader(System.in, java.nio.charset.StandardCharsets.UTF_8));
                String command = input.readLine();
                if (command != null && command.startsWith("adopt ") && command.length() <= 65536) {
                    var evidence = PostgresRestoreCodec.INSTANCE.decodeEvidence(command.substring(6).getBytes(java.nio.charset.StandardCharsets.UTF_8));
                    var status = session.adopt(evidence);
                    System.out.write(io.github.sushiericworkspace.sushiericdatamodel.database.run.PostgresRunCodec.INSTANCE.encode(status.getState()));
                    System.out.write('\n');
                    System.out.flush();
                    if (System.out.checkError()) throw new java.io.IOException();
                    command = input.readLine();
                }
                if (!"close".equals(command)) throw new IllegalArgumentException();
            }
        } catch (Exception failure) {
            // 既知の分類だけを返し、接続情報を含み得るmessage/stackは公開しない。
            String code = "復元objectのACLが閉じていません".equals(failure.getMessage()) ? "RESTORE_ACL" : "HOST_FAILURE";
            System.out.println("{\"error\":\"" + code + "\"}");
            System.exit(3);
        }
    }
}
