package demo;

import javax.sql.XAConnection;
import javax.transaction.xa.XAResource;
import javax.transaction.xa.Xid;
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
import java.util.concurrent.ThreadLocalRandom;

/**
 * What two-phase commit costs, with Jaybird. The scenarios are explained in bench.py, which does the same with
 * pyfirebirdsql.
 * <pre>
 * java -cp target/demo.jar demo.Bench [--seconds 3] [--rounds 3] [--json file]
 * </pre>
 */
public final class Bench {

    private static final List<String> SCENARIOS =
            List.of("one_db", "one_db_tpc", "two_db", "two_db_tpc", "two_db_tpc_log");
    private static final String[] PARTS = {"work", "prepare", "log", "commit"};
    private static final int ACCOUNTS = 100;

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
            update.executeUpdate();
        }
    }

    private record Run(List<long[]> samples, double seconds) {
    }

    private final Bank a = new Bank("bank_a", false);
    private final Bank b = new Bank("bank_b", false);
    private final Bank xaA = new Bank("bank_a", true);
    private final Bank xaB = new Bank("bank_b", true);
    private final XAConnection logXa = Banks.connect("bank_a");
    private final Connection log = logXa.getConnection();       // in auto-commit mode
    private final PreparedStatement logInsert = log.prepareStatement("insert into tpc_decisions (gtrid) values (?)");
    private final PreparedStatement logDelete = log.prepareStatement("delete from tpc_decisions where gtrid = ?");
    private final String runId = Long.toHexString(System.nanoTime());
    private int counter;

    private Bench() throws Exception {
    }

    /** One transfer; returns the time each part of it took, in the order of PARTS, in nanoseconds. */
    private long[] transfer(String scenario) throws Exception {
        var random = ThreadLocalRandom.current();
        // in either direction, so that no account runs dry
        long amount = random.nextInt(1, 6) * (random.nextBoolean() ? 1 : -1);
        int first = random.nextInt(1, ACCOUNTS + 1);
        int second = (first - 1 + random.nextInt(1, ACCOUNTS)) % ACCOUNTS + 1;      // another one
        boolean oneDb = scenario.startsWith("one_db");

        if (!scenario.contains("_tpc")) {
            Bank other = oneDb ? a : b;
            long t0 = System.nanoTime();
            a.add(first, -amount);
            other.add(second, amount);
            long t1 = System.nanoTime();
            a.connection.commit();
            if (!oneDb) b.connection.commit();
            return new long[] {t1 - t0, 0, 0, System.nanoTime() - t1};
        }

        Bank[] banks = oneDb ? new Bank[] {xaA} : new Bank[] {xaA, xaB};
        Bank other = banks[banks.length - 1];
        Xid[] xids = new Xid[banks.length];
        long t0 = System.nanoTime();
        String gtrid = runId + '-' + ++counter;
        for (int i = 0; i < banks.length; i++) {
            xids[i] = BankXid.of(gtrid, "bank_" + i);
            banks[i].resource.start(xids[i], XAResource.TMNOFLAGS);
        }
        xaA.add(first, -amount);
        other.add(second, amount);
        for (int i = 0; i < banks.length; i++) banks[i].resource.end(xids[i], XAResource.TMSUCCESS);
        long t1 = System.nanoTime();
        for (int i = 0; i < banks.length; i++) banks[i].resource.prepare(xids[i]);
        long t2 = System.nanoTime();
        boolean withLog = scenario.endsWith("_log");
        if (withLog) {
            logInsert.setString(1, gtrid);
            logInsert.executeUpdate();
        }
        long t3 = System.nanoTime();
        for (int i = 0; i < banks.length; i++) banks[i].resource.commit(xids[i], false);
        long t4 = System.nanoTime();
        if (withLog) {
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
        return new Run(samples, (System.nanoTime() - start) / 1e9);
    }

    private static String query(Connection connection, String sql) throws SQLException {
        try (Statement statement = connection.createStatement(); ResultSet row = statement.executeQuery(sql)) {
            row.next();
            return row.getString(1);
        }
    }

    /** All the money there is: transfers must not change it. */
    private long total() throws SQLException {
        long total = 0;
        for (Bank bank : List.of(a, b)) {
            total += Long.parseLong(query(bank.connection, "select sum(balance) from accounts"));
            bank.connection.commit();
        }
        return total;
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

    private static String summary(String scenario, List<Run> runs) {
        List<long[]> samples = runs.stream().flatMap(r -> r.samples.stream()).toList();
        double[] ms = samples.stream().mapToDouble(s -> Arrays.stream(s).sum() / 1e6).toArray();
        double rate = median(runs.stream().mapToDouble(r -> r.samples.size() / r.seconds).toArray());
        List<String> parts = new ArrayList<>();
        for (int i = 0; i < PARTS.length; i++) {
            if (PARTS[i].equals("prepare") && !scenario.contains("_tpc")) continue;
            if (PARTS[i].equals("log") && !scenario.endsWith("_log")) continue;
            int part = i;
            parts.add(String.format(Locale.ROOT, "\"%s\": %.3f", PARTS[i],
                    median(samples.stream().mapToDouble(s -> s[part] / 1e6).toArray())));
        }
        String partsJson = "{" + String.join(", ", parts) + "}";
        System.out.printf(Locale.ROOT, "%-15s %8.1f/s  median %7.3f ms  p95 %7.3f ms  %s%n",
                scenario, rate, median(ms), p95(ms), partsJson);
        return String.format(Locale.ROOT, "  \"%s\": {\"per_second\": %.1f, \"median_ms\": %.3f, \"p95_ms\": %.3f, "
                + "\"parts_ms\": %s, \"transfers\": %d}", scenario, rate, median(ms), p95(ms), partsJson, ms.length);
    }

    public static void main(String[] args) throws Exception {
        double seconds = 3;
        int rounds = 3;
        String json = null;
        for (int i = 0; i + 1 < args.length; i += 2) {
            switch (args[i]) {
            case "--seconds" -> seconds = Double.parseDouble(args[i + 1]);
            case "--rounds" -> rounds = Integer.parseInt(args[i + 1]);
            case "--json" -> json = args[i + 1];
            default -> throw new IllegalArgumentException(args[i]);
            }
        }

        Bench bench = new Bench();
        long before = bench.total();
        for (String scenario : SCENARIOS) bench.run(scenario, Math.min(1, seconds));    // warm up
        Map<String, List<Run>> runs = new LinkedHashMap<>();
        for (int i = 0; i < rounds; i++) {      // interleaved, so that a slow moment hits them all
            for (String scenario : SCENARIOS) {
                runs.computeIfAbsent(scenario, s -> new ArrayList<>()).add(bench.run(scenario, seconds));
            }
        }
        if (bench.total() != before) throw new IllegalStateException("the total balance changed");

        String server = query(bench.log, "select rdb$get_context('SYSTEM', 'ENGINE_VERSION') from rdb$database");
        List<String> scenarios = new ArrayList<>();
        runs.forEach((scenario, r) -> scenarios.add(summary(scenario, r)));
        if (json != null) {
            Files.writeString(Path.of(json), String.format(Locale.ROOT, """
                    {"driver": "Jaybird", "version": "%s", "runtime": "Java %s", "server": "%s",
                     "seconds": %s, "rounds": %d, "scenarios": {
                    %s
                    }}
                    """, bench.log.getMetaData().getDriverVersion(), System.getProperty("java.version"), server,
                    seconds, rounds, String.join(",\n", scenarios)));
        }
        System.exit(0);
    }
}
