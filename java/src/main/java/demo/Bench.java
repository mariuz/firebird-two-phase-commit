package demo;

import javax.sql.XAConnection;
import javax.transaction.xa.XAException;
import javax.transaction.xa.XAResource;
import javax.transaction.xa.Xid;
import java.io.OutputStream;
import java.io.PrintStream;
import java.nio.file.Files;
import java.nio.file.Path;
import java.sql.Connection;
import java.sql.PreparedStatement;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.sql.Statement;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.CyclicBarrier;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.ThreadLocalRandom;
import java.util.concurrent.TimeUnit;
import java.util.stream.IntStream;

/**
 * What two-phase commit costs, with Jaybird. The scenarios are explained in bench.py, which does the same with
 * pyfirebirdsql. An object of this class is one client.
 * <pre>
 * java -cp target/demo.jar demo.Bench [--scenarios a,b] [--clients 1] [--seconds 3] [--rounds 3]
 *                                    [--shared N] [--rows N] [--json file]
 * java -cp target/demo.jar demo.Bench --recovery &lt;number of transfers&gt; [--json file]
 * </pre>
 */
public final class Bench {

    private static final List<String> SCENARIOS =
            List.of("one_db", "one_db_tpc", "two_db", "two_db_tpc", "two_db_tpc_log",
                    "two_db_tpc_log_parallel", "two_db_tpc_log_batch", "two_db_tpc_log_both");
    private static final String[] PARTS = {"work", "prepare", "log", "commit"};
    private static final int ACCOUNTS = 100;
    private static final int BATCH = 100;

    /** A connection with its prepared statement; XA and ordinary transactions use different ones. */
    private static final class Bank {
        final XAConnection xaConnection;
        final Connection connection;
        final XAResource resource;
        final PreparedStatement update;

        Bank(String name, boolean xa) throws Exception {
            xaConnection = Banks.connect(name);
            connection = xaConnection.getConnection();
            resource = xaConnection.getXAResource();
            connection.setAutoCommit(false);
            update = connection.prepareStatement("update accounts set balance = balance + ? where id = ?");
            // Preparing started a local transaction; XAResource.start() needs a connection without one
            connection.commit();
            if (xa) connection.setAutoCommit(true);
        }

        void add(int account, long amount) throws SQLException {
            update.setLong(1, amount);
            update.setInt(2, account);
            int changed = update.executeUpdate();
            if (changed != 1) {
                // A server bug (Firebird 4.0.7 and 5.0.4, see "Firebird versions" in
                // docs/benchmark.md): rolled back and made again like a conflict
                String message = "the update of account " + account + " changed " + changed + " rows without an error";
                System.err.println("warning: " + message);
                throw new SQLException(message);
            }
        }
    }

    private record Run(List<long[]> samples, double seconds, int conflicts) {
    }

    /** An update failed: another client changed the same row. */
    private static final class Conflict extends Exception {
        Conflict(Throwable cause) {
            super(cause);
        }
    }

    private interface Action {
        void run(int bank) throws Exception;
    }

    private final Bank a = new Bank("bank_a", false);
    private final Bank b = new Bank("bank_b", false);
    private final Bank xaA = new Bank("bank_a", true);
    private final Bank xaB = new Bank("bank_b", true);
    private final XAConnection logXa = Banks.connect("bank_a");
    private final Connection log = logXa.getConnection();       // in auto-commit mode
    private final PreparedStatement logInsert = log.prepareStatement("insert into tpc_decisions (gtrid) values (?)");
    private final PreparedStatement logDelete = log.prepareStatement("delete from tpc_decisions where gtrid = ?");
    // All decisions of this client. Its earlier transfers are complete, so none of them is needed any more.
    private final PreparedStatement logDeleteAll =
            log.prepareStatement("delete from tpc_decisions where gtrid starting with ?");
    private final ExecutorService helper = Executors.newSingleThreadExecutor();
    private final String runId = UUID.randomUUID().toString().replace("-", "");
    private final int firstAccount;
    private final int accounts;
    private final int rows;
    private int conflicts;
    private int counter;
    private int decisions;      // not deleted yet

    private Bench(int firstAccount, int accounts, int rows) throws Exception {
        this.firstAccount = firstAccount;
        this.accounts = accounts;
        this.rows = rows;
    }

    /** Accounts of this client, different ones, in ascending order. */
    private int[] pick(int count) {
        return ThreadLocalRandom.current().ints(firstAccount, firstAccount + accounts).distinct().limit(count)
                .sorted().toArray();
    }

    /** One transfer, made again after a conflict; the failed tries count as work. */
    private long[] transfer(String scenario) throws Exception {
        long start = System.nanoTime();
        while (true) {
            try {
                long[] parts = tryTransfer(scenario);
                parts[0] += System.nanoTime() - start - Arrays.stream(parts).sum();
                return parts;
            } catch (Conflict e) {
                conflicts++;
            }
        }
    }

    /** Do something with every database, one after the other or at the same time. */
    private void each(int banks, Action action, boolean parallel) throws Exception {
        if (!parallel) {
            for (int i = 0; i < banks; i++) action.run(i);
            return;
        }
        Future<?> other = helper.submit(() -> {
            action.run(1);
            return null;
        });
        try {
            action.run(0);
        } finally {
            other.get();
        }
    }

    private void deleteDecisions() throws SQLException {
        if (decisions == 0) return;
        logDeleteAll.setString(1, runId);
        logDeleteAll.executeUpdate();
        decisions = 0;
    }

    /** One try; returns the time each part of it took, in the order of PARTS, in nanoseconds. */
    private long[] tryTransfer(String scenario) throws Exception {
        var random = ThreadLocalRandom.current();
        // in either direction, so that no account runs dry. In the order of the accounts, so that two transfers
        // cannot wait for each other in one database.
        long amount = random.nextInt(1, 6) * (random.nextBoolean() ? 1 : -1);
        int[] firsts, seconds;
        if (rows == 1) {
            int offset = random.nextInt(accounts);
            firsts = new int[] {firstAccount + offset};
            seconds = new int[] {firstAccount + (offset + random.nextInt(1, accounts)) % accounts};   // another one
        } else {
            firsts = pick(rows);
            seconds = pick(rows);
        }
        boolean oneDb = scenario.startsWith("one_db");

        if (!scenario.contains("_tpc")) {
            Bank other = oneDb ? a : b;
            long t0 = System.nanoTime();
            try {
                for (int first : firsts) a.add(first, -amount);
                for (int second : seconds) other.add(second, amount);
            } catch (SQLException e) {
                a.connection.rollback();
                b.connection.rollback();
                throw new Conflict(e);
            }
            long t1 = System.nanoTime();
            a.connection.commit();
            if (!oneDb) b.connection.commit();
            return new long[] {t1 - t0, 0, 0, System.nanoTime() - t1};
        }

        Bank[] banks = oneDb ? new Bank[] {xaA} : new Bank[] {xaA, xaB};
        Bank other = banks[banks.length - 1];
        Xid[] xids = new Xid[banks.length];
        boolean parallel = scenario.endsWith("_parallel") || scenario.endsWith("_both");
        long t0 = System.nanoTime();
        String gtrid = runId + '-' + ++counter;
        for (int i = 0; i < banks.length; i++) {
            xids[i] = BankXid.of(gtrid, "bank_" + i);
            banks[i].resource.start(xids[i], XAResource.TMNOFLAGS);
        }
        try {
            for (int first : firsts) xaA.add(first, -amount);
            for (int second : seconds) other.add(second, amount);
        } catch (SQLException e) {
            // Only here: an error in the two phases is no conflict, and must not be hidden
            for (int i = 0; i < banks.length; i++) {
                try {
                    banks[i].resource.end(xids[i], XAResource.TMFAIL);
                } catch (XAException e2) {
                    // marked for rollback only: rolled back below all the same
                }
                try {
                    banks[i].resource.rollback(xids[i]);
                } catch (XAException e2) {
                    e.addSuppressed(e2);
                }
            }
            throw new Conflict(e);
        }
        for (int i = 0; i < banks.length; i++) banks[i].resource.end(xids[i], XAResource.TMSUCCESS);
        long t1 = System.nanoTime();
        each(banks.length, i -> banks[i].resource.prepare(xids[i]), parallel);
        long t2 = System.nanoTime();
        boolean withLog = scenario.contains("_log");
        if (withLog) {
            logInsert.setString(1, gtrid);
            logInsert.executeUpdate();
        }
        long t3 = System.nanoTime();
        each(banks.length, i -> banks[i].resource.commit(xids[i], false), parallel);
        long t4 = System.nanoTime();
        if (scenario.endsWith("_batch") || scenario.endsWith("_both")) {
            if (++decisions == BATCH) deleteDecisions();
        } else if (withLog) {
            logDelete.setString(1, gtrid);
            logDelete.executeUpdate();
        }
        long t5 = System.nanoTime();
        return new long[] {t1 - t0, t2 - t1, withLog ? (t3 - t2) + (t5 - t4) : 0, t4 - t3};
    }

    private Run run(String scenario, double seconds) throws Exception {
        List<long[]> samples = new ArrayList<>();
        long start = System.nanoTime();
        long end = start + (long) (seconds * 1e9);
        while (System.nanoTime() < end) samples.add(transfer(scenario));
        deleteDecisions();
        int counted = conflicts;
        conflicts = 0;
        return new Run(samples, (System.nanoTime() - start) / 1e9, counted);
    }

    private static String query(String bank, String sql) throws SQLException {
        XAConnection xaConnection = Banks.connect(bank);
        try (Connection connection = xaConnection.getConnection(); Statement statement = connection.createStatement();
             ResultSet row = statement.executeQuery(sql)) {
            row.next();
            return row.getString(1);
        } finally {
            xaConnection.close();
        }
    }

    /** All the money there is: transfers must not change it. */
    private static long total() throws SQLException {
        String sql = "select sum(balance) from accounts";
        return Long.parseLong(query("bank_a", sql)) + Long.parseLong(query("bank_b", sql));
    }

    private static double median(double[] values) {
        double[] sorted = values.clone();
        Arrays.sort(sorted);
        int middle = sorted.length / 2;
        return sorted.length % 2 == 0 ? (sorted[middle - 1] + sorted[middle]) / 2 : sorted[middle];
    }

    private static double p95(double[] values) {
        double[] sorted = values.clone();
        Arrays.sort(sorted);
        return sorted[(int) (sorted.length * 0.95)];
    }

    /** {@code clients} has the runs of each client, one for every round. */
    private static String summary(String scenario, List<List<Run>> clients, int rounds) {
        List<long[]> samples = clients.stream().flatMap(List::stream).flatMap(r -> r.samples.stream()).toList();
        double[] ms = samples.stream().mapToDouble(s -> Arrays.stream(s).sum() / 1e6).toArray();
        double rate = median(IntStream.range(0, rounds).mapToDouble(i -> clients.stream()
                .mapToDouble(runs -> runs.get(i).samples.size() / runs.get(i).seconds).sum()).toArray());
        List<String> parts = new ArrayList<>();
        for (int i = 0; i < PARTS.length; i++) {
            if (PARTS[i].equals("prepare") && !scenario.contains("_tpc")) continue;
            if (PARTS[i].equals("log") && !scenario.contains("_log")) continue;
            int part = i;
            // The mean, not the median: deleting a batch is rare and slow
            parts.add(String.format(Locale.ROOT, "\"%s\": %.3f", PARTS[i],
                    samples.stream().mapToDouble(s -> s[part] / 1e6).average().orElse(0)));
        }
        String partsJson = "{" + String.join(", ", parts) + "}";
        int conflicts = clients.stream().flatMap(List::stream).mapToInt(Run::conflicts).sum();
        System.out.printf(Locale.ROOT, "%-24s %8.1f/s  median %7.3f ms  p95 %7.3f ms  %s  %d conflicts%n",
                scenario, rate, median(ms), p95(ms), partsJson, conflicts);
        return String.format(Locale.ROOT, "  \"%s\": {\"per_second\": %.1f, \"median_ms\": %.3f, \"p95_ms\": %.3f, "
                + "\"parts_ms\": %s, \"transfers\": %d, \"conflicts\": %d}",
                scenario, rate, median(ms), p95(ms), partsJson, ms.length, conflicts);
    }

    /** One client: a thread, in step with the others. */
    private static Map<String, List<Run>> client(int firstAccount, int accounts, int rows, List<String> scenarios,
            double seconds, int rounds, CyclicBarrier barrier) throws Exception {
        try {
            Bench bench = new Bench(firstAccount, accounts, rows);
            Map<String, List<Run>> runs = new LinkedHashMap<>();
            for (String scenario : scenarios) {         // warm up
                barrier.await(120, TimeUnit.SECONDS);
                bench.run(scenario, Math.min(1, seconds));
            }
            for (int i = 0; i < rounds; i++) {          // interleaved, so that a slow moment hits them all
                for (String scenario : scenarios) {
                    barrier.await(120, TimeUnit.SECONDS);
                    runs.computeIfAbsent(scenario, s -> new ArrayList<>()).add(bench.run(scenario, seconds));
                }
            }
            return runs;
        } catch (Exception e) {
            barrier.reset();                            // do not let the others wait
            throw e;
        }
    }

    private static String benchTransfers(List<String> scenarios, int clients, double seconds, int rounds,
            int shared, int rows) throws Exception {
        if (!SCENARIOS.containsAll(scenarios)) throw new IllegalArgumentException("no such scenario: " + scenarios);
        long before = total();
        int size = shared > 0 ? shared : ACCOUNTS / clients;
        if (rows > size) throw new IllegalArgumentException("--rows " + rows + " needs as many accounts for each client");
        CyclicBarrier barrier = new CyclicBarrier(clients);
        ExecutorService pool = Executors.newFixedThreadPool(clients);
        List<Future<Map<String, List<Run>>>> futures = new ArrayList<>();
        for (int i = 0; i < clients; i++) {
            int first = shared > 0 ? 1 : i * size + 1;
            futures.add(pool.submit(() -> client(first, size, rows, scenarios, seconds, rounds, barrier)));
        }
        List<Map<String, List<Run>>> results = new ArrayList<>();
        for (var future : futures) results.add(future.get());
        if (total() != before) throw new IllegalStateException("the total balance changed");
        List<String> summaries = new ArrayList<>();
        for (String scenario : scenarios) {
            summaries.add(summary(scenario, results.stream().map(r -> r.get(scenario)).toList(), rounds));
        }
        return String.format(Locale.ROOT, "\"clients\": %d, \"seconds\": %s, \"rounds\": %d, \"shared\": %d, "
                + "\"rows\": %d, \"scenarios\": {%n%s%n}", clients, seconds, rounds, shared, rows,
                String.join(",\n", summaries));
    }

    /** See bench_recovery() in bench.py. */
    private static String benchRecovery(int count) throws Exception {
        long before = total();
        Map<String, Bank> banks = new LinkedHashMap<>();
        for (String name : List.of("bank_a", "bank_b")) banks.put(name, new Bank(name, true));
        try (var log = new Transfer.DecisionLog()) {
            for (int i = 0; i < count; i++) {
                String gtrid = UUID.randomUUID().toString();
                for (String name : banks.keySet()) {
                    Bank bank = banks.get(name);
                    Xid xid = BankXid.of(gtrid, name);
                    bank.resource.start(xid, XAResource.TMNOFLAGS);
                    bank.add(i + 1, name.equals("bank_a") ? -1 : 1);
                    bank.resource.end(xid, XAResource.TMSUCCESS);
                    bank.resource.prepare(xid);
                }
                if (i % 2 == 0) log.commitDecided(gtrid);
            }
        }
        for (Bank bank : banks.values()) bank.xaConnection.close();     // what is prepared stays in limbo
        Thread.sleep(1000);                                             // let the server notice

        PrintStream out = System.out;
        System.setOut(new PrintStream(OutputStream.nullOutputStream()));
        Map<String, XAConnection> recovered = new LinkedHashMap<>();
        Map<String, String> problems;
        long start = System.nanoTime();
        try (var log = new Transfer.DecisionLog()) {
            problems = Transfer.recover(recovered, log);
        }
        double seconds = (System.nanoTime() - start) / 1e9;
        System.setOut(out);
        recovered.values().forEach(Transfer::closeQuietly);
        int left = 0;
        for (String name : banks.keySet()) {
            left += Integer.parseInt(query(name,
                    "select count(*) from rdb$transactions where rdb$transaction_state = 1"));
        }
        if (!problems.isEmpty() || left > 0 || total() != before) {
            throw new IllegalStateException("recovery failed: " + problems + ", " + left + " left in limbo");
        }
        System.out.printf(Locale.ROOT, "recovery of %d transfers: %.3f s, %.2f ms each%n",
                count, seconds, seconds * 1000 / count);
        return String.format(Locale.ROOT, "\"transfers\": %d, \"recovery_seconds\": %.4f", count, seconds);
    }

    private static String driverVersion() throws SQLException {
        XAConnection xaConnection = Banks.connect("bank_a");
        try (Connection connection = xaConnection.getConnection()) {
            return connection.getMetaData().getDriverVersion();
        } finally {
            xaConnection.close();
        }
    }

    public static void main(String[] args) throws Exception {
        List<String> scenarios = SCENARIOS;
        int clients = 1;
        double seconds = 3;
        int rounds = 3;
        int recovery = 0;
        int shared = 0;
        int rows = 1;
        String json = null;
        for (int i = 0; i + 1 < args.length; i += 2) {
            switch (args[i]) {
            case "--scenarios" -> scenarios = List.of(args[i + 1].split(","));
            case "--clients" -> clients = Integer.parseInt(args[i + 1]);
            case "--seconds" -> seconds = Double.parseDouble(args[i + 1]);
            case "--rounds" -> rounds = Integer.parseInt(args[i + 1]);
            case "--recovery" -> recovery = Integer.parseInt(args[i + 1]);
            case "--shared" -> shared = Integer.parseInt(args[i + 1]);
            case "--rows" -> rows = Integer.parseInt(args[i + 1]);
            case "--json" -> json = args[i + 1];
            default -> throw new IllegalArgumentException(args[i]);
            }
        }
        String result;
        try {
            result = recovery > 0 ? benchRecovery(recovery) : benchTransfers(scenarios, clients, seconds, rounds, shared, rows);
        } catch (Exception e) {
            e.printStackTrace();
            System.exit(1);         // other threads may still be running
            return;
        }
        if (json != null) {
            Files.writeString(Path.of(json), String.format(
                    "{\"driver\": \"Jaybird\", \"version\": \"%s\", \"runtime\": \"Java %s\", \"server\": \"%s\",%n%s}%n",
                    driverVersion(), System.getProperty("java.version"),
                    query("bank_a", "select rdb$get_context('SYSTEM', 'ENGINE_VERSION') from rdb$database"), result));
        }
        System.exit(0);
    }
}
