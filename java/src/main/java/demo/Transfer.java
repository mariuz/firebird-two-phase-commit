package demo;

import javax.sql.XAConnection;
import javax.transaction.xa.XAException;
import javax.transaction.xa.XAResource;
import javax.transaction.xa.Xid;
import java.nio.charset.StandardCharsets;
import java.sql.Connection;
import java.sql.PreparedStatement;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.sql.Statement;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.UUID;

/**
 * A transfer between two databases with two-phase commit, and its recovery: the same as transfer.py, with the same
 * decision log, so that either program can finish what the other left behind.
 * <pre>
 * java -cp target/demo.jar demo.Transfer &lt;from account&gt; &lt;to account&gt; &lt;amount&gt; [--crash prepared|decided|half]
 * java -cp target/demo.jar demo.Transfer --recover
 * </pre>
 * In an application server a transaction manager does all this.
 */
public final class Transfer {

    /** Firebird error code of "transaction is not in limbo". */
    private static final int NOT_IN_LIMBO = 335544353;

    /** Global transactions whose commit was decided; see DecisionLog in transfer.py. */
    private static final class DecisionLog implements AutoCloseable {
        private final XAConnection xaConnection = Banks.connect("bank_a");
        private final Connection connection = xaConnection.getConnection();     // in auto-commit mode

        DecisionLog() throws SQLException {
        }

        private void execute(String sql, String gtrid) throws SQLException {
            try (PreparedStatement statement = connection.prepareStatement(sql)) {
                statement.setString(1, gtrid);
                statement.executeUpdate();
            }
        }

        void commitDecided(String gtrid) throws SQLException {
            execute("insert into tpc_decisions (gtrid) values (?)", gtrid);
        }

        void forget(String gtrid) throws SQLException {
            execute("delete from tpc_decisions where gtrid = ?", gtrid);
        }

        Set<String> decided() throws SQLException {
            Set<String> gtrids = new HashSet<>();
            try (Statement statement = connection.createStatement();
                 ResultSet rows = statement.executeQuery("select gtrid from tpc_decisions")) {
                while (rows.next()) gtrids.add(rows.getString(1));
            }
            return gtrids;
        }

        @Override
        public void close() throws SQLException {
            xaConnection.close();
        }
    }

    private static void crashIf(String point, String crash) {
        if (point.equals(crash)) {
            System.out.println("crash: " + point);
            System.out.flush();
            Runtime.getRuntime().halt(1);       // no clean-up at all, as in a real crash
        }
    }

    private static void work(XAConnection bank, Xid xid, int account, long amount) throws Exception {
        XAResource resource = bank.getXAResource();
        try (Connection connection = bank.getConnection()) {
            resource.start(xid, XAResource.TMNOFLAGS);
            try {
                Banks.addToBalance(connection, account, amount);
            } finally {
                resource.end(xid, XAResource.TMSUCCESS);
            }
        }
    }

    private static String transfer(Map<String, XAConnection> banks, DecisionLog log,
            int fromAccount, int toAccount, long amount, String crash) throws Exception {
        String gtrid = UUID.randomUUID().toString();        // the same for all branches of this transfer
        Map<XAResource, Xid> begun = new LinkedHashMap<>();
        try {
            for (String name : banks.keySet()) {
                XAConnection bank = banks.get(name);
                Xid xid = BankXid.of(gtrid, name);
                begun.put(bank.getXAResource(), xid);
                boolean from = name.equals("bank_a");
                work(bank, xid, from ? fromAccount : toAccount, from ? -amount : amount);
            }
            for (var branch : begun.entrySet()) {           // first phase
                branch.getKey().prepare(branch.getValue());
            }
        } catch (Exception e) {
            for (var branch : begun.entrySet()) {
                try {
                    branch.getKey().rollback(branch.getValue());
                } catch (XAException e2) {
                    e.addSuppressed(e2);
                }
            }
            throw e;
        }
        crashIf("prepared", crash);

        log.commitDecided(gtrid);       // from here on there is no way back
        crashIf("decided", crash);

        for (var branch : begun.entrySet()) {               // second phase
            branch.getKey().commit(branch.getValue(), false);
            crashIf("half", crash);
        }
        log.forget(gtrid);
        return gtrid;
    }

    /** Finish what an interrupted run left behind; see recover() in transfer.py. */
    private static void recover(Map<String, XAConnection> banks, DecisionLog log) throws Exception {
        Set<String> decided = log.decided();
        for (String name : banks.keySet()) {
            XAResource resource = banks.get(name).getXAResource();
            for (Xid xid : resource.recover(XAResource.TMSTARTRSCAN | XAResource.TMENDRSCAN)) {
                if (xid.getFormatId() != Banks.FORMAT_ID) continue;     // not ours
                String gtrid = new String(xid.getGlobalTransactionId(), StandardCharsets.UTF_8);
                boolean commit = decided.contains(gtrid);
                try {
                    if (commit) {
                        resource.commit(xid, false);
                    } else {
                        resource.rollback(xid);
                    }
                } catch (XAException e) {
                    // Jaybird 6.0.7 also returns transactions that were resolved earlier
                    if (isNotInLimbo(e)) continue;
                    throw e;
                }
                System.out.println(name + (commit ? ": committed " : ": rolled back ") + gtrid);
            }
        }
        for (String gtrid : decided) log.forget(gtrid);     // every branch is resolved now
    }

    private static boolean isNotInLimbo(Throwable e) {
        for (Throwable t = e; t != null; t = t.getCause()) {
            if (t instanceof SQLException sql && sql.getErrorCode() == NOT_IN_LIMBO) return true;
        }
        return false;
    }

    private static long balance(XAConnection bank, int account) throws SQLException {
        try (Connection connection = bank.getConnection()) {
            return Banks.balance(connection, account);
        }
    }

    public static void main(String[] args) throws Exception {
        String crash = null;
        boolean onlyRecover = false;
        List<Integer> numbers = new ArrayList<>();
        for (int i = 0; i < args.length; i++) {
            switch (args[i]) {
            case "--crash" -> crash = args[++i];
            case "--recover" -> onlyRecover = true;
            default -> numbers.add(Integer.valueOf(args[i]));
            }
        }
        if (numbers.size() != (onlyRecover ? 0 : 3)) {
            System.err.println("give two accounts and an amount, or --recover");
            System.exit(2);
        }

        Map<String, XAConnection> banks = new LinkedHashMap<>();
        banks.put("bank_a", Banks.connect("bank_a"));
        banks.put("bank_b", Banks.connect("bank_b"));
        int status = 0;
        try (DecisionLog log = new DecisionLog()) {
            recover(banks, log);
            if (!onlyRecover) {
                int from = numbers.get(0), to = numbers.get(1), amount = numbers.get(2);
                try {
                    String gtrid = transfer(banks, log, from, to, amount, crash);
                    System.out.printf("transferred %d (%s)%n", amount, gtrid);
                    System.out.printf("bank_a account %d: %d%n", from, balance(banks.get("bank_a"), from));
                    System.out.printf("bank_b account %d: %d%n", to, balance(banks.get("bank_b"), to));
                } catch (SQLException e) {
                    System.err.println("nothing transferred: " + e.getMessage());
                    status = 1;
                }
            }
        }
        for (XAConnection bank : banks.values()) bank.close();
        System.exit(status);
    }
}
