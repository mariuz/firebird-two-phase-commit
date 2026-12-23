package demo;

import org.firebirdsql.gds.TransactionParameterBuffer;
import org.firebirdsql.jaybird.fb.constants.TpbItems;
import org.firebirdsql.jdbc.FirebirdConnection;

import javax.sql.XAConnection;
import javax.transaction.xa.XAException;
import javax.transaction.xa.XAResource;
import javax.transaction.xa.Xid;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.sql.Connection;
import java.sql.PreparedStatement;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.sql.Statement;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;

/**
 * A transfer between two databases with two-phase commit, and its recovery: the same as transfer.py, with the same
 * decision log, so that either program can finish what the other left behind.
 * <pre>
 * java -cp target/demo.jar demo.Transfer &lt;from account&gt; &lt;to account&gt; &lt;amount&gt;
 * java -cp target/demo.jar demo.Transfer --recover
 * </pre>
 * {@code --parallel} and {@code --batch N} as in transfer.py.
 * The other options and the exit status are explained in transfer.py.
 * In an application server a transaction manager does all this.
 */
public final class Transfer {

    /** Milliseconds before each new try of the second phase; see RETRY_AFTER in transfer.py. */
    private static final long[] RETRY_AFTER = {200, 500, 1500};

    /** Firebird error code of "transaction is not in limbo". */
    private static final int NOT_IN_LIMBO = 335544353;

    /** The transfer is neither complete nor undone: recovery will end it. */
    private static final class Unfinished extends Exception {
        Unfinished(String message) {
            super(message);
        }
    }

    /** Only one coordinator at a time; see CoordinatorLock in transfer.py. */
    private static final class CoordinatorLock implements AutoCloseable {
        private static final int TIMEOUT = 5;       // seconds
        private final XAConnection xaConnection = Banks.connect("bank_a");

        CoordinatorLock() throws SQLException {
            try {
                FirebirdConnection connection = xaConnection.getConnection().unwrap(FirebirdConnection.class);
                connection.setAutoCommit(false);
                TransactionParameterBuffer tpb = connection.createTransactionParameterBuffer();
                tpb.addArgument(TpbItems.isc_tpb_write);
                tpb.addArgument(TpbItems.isc_tpb_read_committed);
                tpb.addArgument(TpbItems.isc_tpb_rec_version);
                tpb.addArgument(TpbItems.isc_tpb_wait);
                tpb.addArgument(TpbItems.isc_tpb_lock_timeout, TIMEOUT);
                connection.setTransactionParameters(tpb);
                try (Statement statement = connection.createStatement()) {
                    statement.executeUpdate("update tpc_coordinator set started_at = current_timestamp");
                }
            } catch (SQLException e) {
                close();
                throw e;
            }
        }

        @Override
        public void close() {
            closeQuietly(xaConnection);
        }
    }

    /** Global transactions whose commit was decided; see DecisionLog in transfer.py. */
    static final class DecisionLog implements AutoCloseable {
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

        /** In one transaction. */
        void forgetAll(Set<String> gtrids) throws SQLException {
            connection.setAutoCommit(false);
            try (PreparedStatement statement = connection.prepareStatement("delete from tpc_decisions where gtrid = ?")) {
                for (String gtrid : gtrids) {
                    statement.setString(1, gtrid);
                    statement.executeUpdate();
                }
                connection.commit();
            } finally {
                connection.setAutoCommit(true);     // rolls back what is not committed
            }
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
        public void close() {
            closeQuietly(xaConnection);
        }
    }

    /** What the command line asks for besides the transfer. */
    private static final class Options {
        boolean parallel;
        int batch = 1;
    }

    private interface BranchAction {
        void run(XAResource resource, Xid xid) throws XAException;
    }

    /** The action for all branches at the same time. Returns the exceptions by branch qualifier. */
    private static Map<String, XAException> atOnce(Map<XAResource, Xid> branches, BranchAction action)
            throws InterruptedException {
        ExecutorService pool = Executors.newFixedThreadPool(branches.size());
        try {
            Map<Xid, Future<?>> futures = new LinkedHashMap<>();
            branches.forEach((resource, xid) -> futures.put(xid, pool.submit(() -> {
                action.run(resource, xid);
                return null;
            })));
            Map<String, XAException> failed = new LinkedHashMap<>();
            for (var future : futures.entrySet()) {
                try {
                    future.getValue().get();
                } catch (ExecutionException e) {
                    if (!(e.getCause() instanceof XAException xa)) throw new IllegalStateException(e.getCause());
                    failed.put(new String(future.getKey().getBranchQualifier(), StandardCharsets.UTF_8), xa);
                }
            }
            return failed;
        } finally {
            pool.shutdown();
        }
    }

    /** The mishaps asked for on the command line. */
    private static final class Trouble {
        String crash;
        String pause;

        void at(String point) throws IOException {
            if (point.equals(pause)) {
                System.out.println("paused: " + point);
                System.in.read();
            }
            if (point.equals(crash)) {
                System.out.println("crash: " + point);
                System.out.flush();
                Runtime.getRuntime().halt(1);       // no clean-up at all, as in a real crash
            }
        }
    }

    static void closeQuietly(XAConnection connection) {
        try {
            connection.close();
        } catch (SQLException e) {
            // it was lost before
        }
    }

    /** XAException often says nothing itself. */
    private static String message(Throwable e) {
        Throwable t = e.getCause() != null ? e.getCause() : e;
        return String.valueOf(t.getMessage()).replaceAll("\\s+", " ");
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
            int fromAccount, int toAccount, long amount, Trouble trouble, Options options) throws Exception {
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
            trouble.at("working");
            if (options.parallel) {                         // first phase
                for (XAException e : atOnce(begun, XAResource::prepare).values()) throw e;
            }
            boolean first = true;
            for (var branch : options.parallel ? Map.<XAResource, Xid>of().entrySet() : begun.entrySet()) {
                branch.getKey().prepare(branch.getValue());
                if (first) trouble.at("between-prepares");
                first = false;
            }
        } catch (Exception e) {
            for (var branch : begun.entrySet()) {
                try {
                    branch.getKey().rollback(branch.getValue());
                } catch (XAException e2) {
                    // Go on with the others. Without its connection, this branch is rolled back by the server or,
                    // if prepared, by the next recovery.
                    e.addSuppressed(e2);
                }
            }
            throw e;
        }
        trouble.at("prepared");

        try {
            log.commitDecided(gtrid);       // from here on there is no way back
        } catch (SQLException e) {
            // Was it written or not? Only the log can tell, so leave it to recovery.
            throw new Unfinished("the decision may not have been written: " + message(e));
        }
        trouble.at("decided");

        Map<String, Exception> failed = new LinkedHashMap<>();   // a failed commit is not a "no", only a "not yet"
        if (options.parallel) {                             // second phase
            failed.putAll(atOnce(begun, (resource, xid) -> resource.commit(xid, false)));
        }
        for (var branch : options.parallel ? Map.<XAResource, Xid>of().entrySet() : begun.entrySet()) {
            try {
                branch.getKey().commit(branch.getValue(), false);
            } catch (XAException e) {
                String name = new String(branch.getValue().getBranchQualifier(), StandardCharsets.UTF_8);
                failed.put(name, e);
            }
            trouble.at("half");
        }
        for (long pause : RETRY_AFTER) {
            if (failed.isEmpty()) break;
            Thread.sleep(pause);
            for (String name : List.copyOf(failed.keySet())) {
                try {
                    commitAgain(name, gtrid);
                    failed.remove(name);
                } catch (SQLException | XAException e) {
                    failed.put(name, e);
                }
            }
        }
        if (!failed.isEmpty()) {
            List<String> problems = failed.entrySet().stream()
                    .map(f -> f.getKey() + ": " + message(f.getValue())).toList();
            throw new Unfinished("decided, but not committed everywhere: " + String.join("; ", problems));
        }
        if (options.batch == 1) {
            try {
                log.forget(gtrid);
            } catch (SQLException e) {
                // the transfer is complete, and recovery will tidy up
            }
        }
        return gtrid;
    }

    /** Commit the branch of this bank through a new connection; see commit_again() in transfer.py. */
    private static void commitAgain(String name, String gtrid) throws SQLException, XAException {
        XAConnection connection = Banks.connect(name);
        try {
            XAResource resource = connection.getXAResource();
            byte[] wantedGtrid = gtrid.getBytes(StandardCharsets.UTF_8);
            byte[] wantedBqual = name.getBytes(StandardCharsets.UTF_8);
            for (Xid xid : resource.recover(XAResource.TMSTARTRSCAN | XAResource.TMENDRSCAN)) {
                if (xid.getFormatId() == Banks.FORMAT_ID && Arrays.equals(xid.getGlobalTransactionId(), wantedGtrid)
                        && Arrays.equals(xid.getBranchQualifier(), wantedBqual)) {
                    try {
                        resource.commit(xid, false);
                    } catch (XAException e) {
                        // Jaybird 6.0.7 also returns transactions that were resolved: then the first commit got through
                        if (!isNotInLimbo(e)) throw e;
                    }
                    return;
                }
            }
        } finally {
            connection.close();
        }
    }

    /**
     * Finish what an interrupted run left behind; see recover() in transfer.py.
     *
     * @param banks receives the connections
     * @return the problems by bank
     */
    static Map<String, String> recover(Map<String, XAConnection> banks, DecisionLog log) throws SQLException {
        return recover(banks, log, new Trouble(), 1);
    }

    private static Map<String, String> recover(Map<String, XAConnection> banks, DecisionLog log, Trouble trouble,
            int batch) throws SQLException {
        Set<String> decided = log.decided();
        Map<String, String> problems = new LinkedHashMap<>();
        for (String name : List.of("bank_a", "bank_b")) {
            try {
                banks.put(name, Banks.connect(name));
                recover(name, banks.get(name).getXAResource(), decided, trouble);
            } catch (SQLException | XAException | IOException e) {
                problems.put(name, message(e));             // go on with the others
            }
        }
        if (problems.isEmpty() && decided.size() >= batch) {
            // Every branch is resolved. Otherwise the decisions are still needed.
            log.forgetAll(decided);
        }
        return problems;
    }

    private static void recover(String name, XAResource resource, Set<String> decided, Trouble trouble)
            throws XAException, IOException {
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
            trouble.at("recovering");
        }
    }

    private static boolean isNotInLimbo(Throwable e) {
        for (Throwable t = e; t != null; t = t.getCause()) {
            if (t instanceof SQLException sql && sql.getErrorCode() == NOT_IN_LIMBO) return true;
        }
        return false;
    }

    private static void printBalance(Map<String, XAConnection> banks, String bank, int account) {
        String balance;
        try (Connection connection = banks.get(bank).getConnection()) {
            balance = String.valueOf(Banks.balance(connection, account));
        } catch (SQLException e) {
            balance = message(e);               // the transfer is complete all the same
        }
        System.out.printf("%s account %d: %s%n", bank, account, balance);
    }

    /** Returns the exit status. */
    private static int run(boolean onlyRecover, List<Integer> numbers, Trouble trouble, Options options) {
        CoordinatorLock lock;
        try {
            lock = new CoordinatorLock();
        } catch (SQLException e) {
            System.err.println("cannot get the lock in bank_a, is another coordinator running? " + message(e));
            return 1;
        }
        Map<String, XAConnection> banks = new LinkedHashMap<>();
        try (lock; DecisionLog log = new DecisionLog()) {
            Map<String, String> problems = recover(banks, log, trouble, options.batch);
            problems.forEach((name, problem) ->
                    System.err.println("recovery not complete, " + name + ": " + problem));
            if (!problems.isEmpty()) {
                if (!onlyRecover) System.err.println("nothing transferred: all databases are needed");
                return 1;
            }
            if (!onlyRecover) {
                int from = numbers.get(0), to = numbers.get(1), amount = numbers.get(2);
                String gtrid = transfer(banks, log, from, to, amount, trouble, options);
                System.out.printf("transferred %d (%s)%n", amount, gtrid);
                printBalance(banks, "bank_a", from);
                printBalance(banks, "bank_b", to);
            }
            return 0;
        } catch (Unfinished e) {
            System.err.println("not finished, run --recover: " + e.getMessage());
            return 3;
        } catch (Exception e) {
            System.err.println("nothing transferred: " + message(e));
            return 1;
        } finally {
            banks.values().forEach(Transfer::closeQuietly);
        }
    }

    public static void main(String[] args) {
        Trouble trouble = new Trouble();
        Options options = new Options();
        boolean onlyRecover = false;
        List<Integer> numbers = new ArrayList<>();
        for (int i = 0; i < args.length; i++) {
            switch (args[i]) {
            case "--crash" -> trouble.crash = args[++i];
            case "--pause" -> trouble.pause = args[++i];
            case "--recover" -> onlyRecover = true;
            case "--parallel" -> options.parallel = true;
            case "--batch" -> options.batch = Integer.parseInt(args[++i]);
            default -> numbers.add(Integer.valueOf(args[i]));
            }
        }
        if (numbers.size() != (onlyRecover ? 0 : 3)) {
            System.err.println("give two accounts and an amount, or --recover");
            System.exit(2);
        }
        if (options.batch < 1) {
            System.err.println("--batch needs a number from 1");
            System.exit(2);
        }
        if (options.parallel && ("between-prepares".equals(trouble.crash) || "half".equals(trouble.crash))) {
            System.err.println("--crash " + trouble.crash + " has no meaning with --parallel");
            System.exit(2);
        }
        System.exit(run(onlyRecover, numbers, trouble, options));
    }
}
