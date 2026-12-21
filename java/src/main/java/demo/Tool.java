package demo;

import javax.sql.XAConnection;
import javax.transaction.xa.XAResource;
import javax.transaction.xa.Xid;
import java.sql.Connection;
import java.util.HexFormat;

/**
 * One step of a two-phase commit at a time. tool.py has the same commands.
 * <pre>
 * java -cp target/demo.jar demo.Tool prepare  &lt;bank&gt; &lt;gtrid&gt; &lt;bqual&gt; &lt;account&gt; &lt;amount&gt;
 * java -cp target/demo.jar demo.Tool recover  &lt;bank&gt;
 * java -cp target/demo.jar demo.Tool commit   &lt;bank&gt; &lt;gtrid&gt; &lt;bqual&gt;
 * java -cp target/demo.jar demo.Tool rollback &lt;bank&gt; &lt;gtrid&gt; &lt;bqual&gt;
 * java -cp target/demo.jar demo.Tool balance  &lt;bank&gt; &lt;account&gt;
 * </pre>
 */
public final class Tool {

    public static void main(String[] args) throws Exception {
        if (args.length < 2) {
            System.err.println("commands: prepare, recover, commit, rollback, balance; see Tool.java");
            System.exit(2);
        }
        XAConnection xaConnection = Banks.connect(args[1]);
        try {
            run(args, xaConnection);
        } finally {
            xaConnection.close();
        }
    }

    private static void run(String[] args, XAConnection xaConnection) throws Exception {
        XAResource resource = xaConnection.getXAResource();
        switch (args[0]) {
        case "prepare" -> {
            Xid xid = BankXid.of(args[2], args[3]);
            try (Connection connection = xaConnection.getConnection()) {
                resource.start(xid, XAResource.TMNOFLAGS);
                Banks.addToBalance(connection, Integer.parseInt(args[4]), Long.parseLong(args[5]));
                resource.end(xid, XAResource.TMSUCCESS);
            }
            resource.prepare(xid);
        }
        case "recover" -> {
            for (Xid xid : resource.recover(XAResource.TMSTARTRSCAN | XAResource.TMENDRSCAN)) {
                HexFormat hex = HexFormat.of();
                System.out.println(xid.getFormatId()
                        + "\thex:" + hex.formatHex(xid.getGlobalTransactionId())
                        + "\thex:" + hex.formatHex(xid.getBranchQualifier()));
            }
        }
        case "commit" -> resource.commit(BankXid.of(args[2], args[3]), false);
        case "rollback" -> resource.rollback(BankXid.of(args[2], args[3]));
        case "balance" -> {
            try (Connection connection = xaConnection.getConnection()) {
                System.out.println(Banks.balance(connection, Integer.parseInt(args[2])));
            }
        }
        default -> throw new IllegalArgumentException("unknown command " + args[0]);
        }
    }
}
