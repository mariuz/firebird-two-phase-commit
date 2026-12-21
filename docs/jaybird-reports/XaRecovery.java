import org.firebirdsql.ds.FBXADataSource;

import javax.sql.XAConnection;
import javax.transaction.xa.XAException;
import javax.transaction.xa.XAResource;
import javax.transaction.xa.Xid;
import java.sql.ResultSet;
import java.sql.Statement;
import java.util.Arrays;

/** java -cp jaybird-6.0.7.jar XaRecovery.java localhost 3050 /path/to/existing.fdb */
public class XaRecovery {

    record TestXid(byte[] getGlobalTransactionId, byte[] getBranchQualifier) implements Xid {
        @Override public int getFormatId() { return 1; }
    }

    static XAConnection connect(String[] args) throws Exception {
        var ds = new FBXADataSource();
        ds.setServerName(args[0]);
        ds.setPortNumber(Integer.parseInt(args[1]));
        ds.setDatabaseName(args[2]);
        ds.setUser("SYSDBA");
        ds.setPassword("masterkey");
        return ds.getXAConnection();
    }

    /** Leave a prepared transaction in limbo. */
    static void prepare(String[] args, Xid xid) throws Exception {
        XAConnection con = connect(args);
        XAResource resource = con.getXAResource();
        resource.start(xid, XAResource.TMNOFLAGS);
        try (var c = con.getConnection(); Statement s = c.createStatement()) {
            s.executeUpdate("insert into xa_test values (1)");
        }
        resource.end(xid, XAResource.TMSUCCESS);
        resource.prepare(xid);
        con.close();
    }

    static boolean recovered(XAResource resource, Xid xid) throws XAException {
        return Arrays.stream(resource.recover(XAResource.TMSTARTRSCAN | XAResource.TMENDRSCAN)).anyMatch(
                x -> Arrays.equals(x.getGlobalTransactionId(), xid.getGlobalTransactionId()));
    }

    interface Action { void run() throws Exception; }

    static void attempt(String what, Action action) {
        try {
            action.run();
            System.out.println(what + ": ok");
        } catch (Exception e) {
            System.out.println(what + ": " + e + (e instanceof XAException x ? ", errorCode " + x.errorCode : ""));
            if (e.getCause() != null) System.out.println("    caused by " + e.getCause());
        }
    }

    public static void main(String[] args) throws Exception {
        XAConnection con = connect(args);
        XAResource resource = con.getXAResource();
        try (var c = con.getConnection(); Statement s = c.createStatement()) {
            ResultSet rs = s.executeQuery("select rdb$get_context('SYSTEM', 'ENGINE_VERSION') from rdb$database");
            rs.next();
            System.out.println("Firebird " + rs.getString(1));
            s.execute("recreate table xa_test (id integer)");
        }
        Xid xid = new TestXid(("test-" + System.nanoTime()).getBytes(), "branch".getBytes());

        prepare(args, xid);
        System.out.println("prepared, recover() returns it: " + recovered(resource, xid));
        attempt("commit", () -> resource.commit(xid, false));
        System.out.println("committed, recover() returns it: " + recovered(resource, xid));
        attempt("commit again", () -> resource.commit(xid, false));
        attempt("forget", () -> resource.forget(xid));
        attempt("delete the row", () -> {
            try (var c = con.getConnection(); Statement s = c.createStatement()) {
                s.executeUpdate("delete from RDB$TRANSACTIONS where RDB$TRANSACTION_STATE in (2, 3)");
            }
        });
        prepare(args, xid);
        attempt("same Xid prepared again, commit", () -> resource.commit(xid, false));
        con.close();
        System.exit(0);
    }
}
