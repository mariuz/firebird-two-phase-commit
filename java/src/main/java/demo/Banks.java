package demo;

import org.firebirdsql.ds.FBXADataSource;

import javax.sql.XAConnection;
import java.sql.Connection;
import java.sql.PreparedStatement;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.util.Map;

/** Where the two databases are, and how to connect to them. */
final class Banks {

    /** Same number as in banks.py. */
    static final int FORMAT_ID = 20261;

    private static final Map<String, String> DATABASES = Map.of(
            // host:port:path
            "bank_a", env("BANK_A", "localhost:13051:/var/lib/firebird/data/bank_a.fdb"),
            "bank_b", env("BANK_B", "localhost:13052:/var/lib/firebird/data/bank_b.fdb"));

    private Banks() {
    }

    private static String env(String name, String defaultValue) {
        String value = System.getenv(name);
        return value != null ? value : defaultValue;
    }

    static XAConnection connect(String bank) throws SQLException {
        String[] parts = DATABASES.get(bank).split(":", 3);
        FBXADataSource dataSource = new FBXADataSource();
        dataSource.setServerName(parts[0]);
        dataSource.setPortNumber(Integer.parseInt(parts[1]));
        dataSource.setDatabaseName(parts[2]);
        dataSource.setUser(env("FB_USER", "SYSDBA"));
        dataSource.setPassword(env("FB_PASSWORD", "masterkey"));
        dataSource.setCharSet("UTF-8");
        return dataSource.getXAConnection();
    }

    /** One branch of a transfer: the work done in one database. */
    static void addToBalance(Connection connection, int account, long amount) throws SQLException {
        try (PreparedStatement update = connection.prepareStatement(
                "update accounts set balance = balance + ? where id = ?")) {
            update.setLong(1, amount);
            update.setInt(2, account);
            if (update.executeUpdate() != 1) throw new SQLException("no account " + account);
        }
    }

    static long balance(Connection connection, int account) throws SQLException {
        try (PreparedStatement select = connection.prepareStatement(
                "select balance from accounts where id = ?")) {
            select.setInt(1, account);
            try (ResultSet row = select.executeQuery()) {
                row.next();
                return row.getLong(1);
            }
        }
    }
}
