package demo;

import com.arjuna.ats.arjuna.common.CoreEnvironmentBeanException;
import com.arjuna.ats.arjuna.common.ObjectStoreEnvironmentBean;
import com.arjuna.ats.arjuna.common.Uid;
import com.arjuna.ats.arjuna.common.arjPropertyManager;
import com.arjuna.ats.arjuna.common.recoveryPropertyManager;
import com.arjuna.ats.arjuna.objectstore.StoreManager;
import com.arjuna.ats.arjuna.recovery.RecoveryManager;
import com.arjuna.ats.arjuna.state.InputObjectState;
import com.arjuna.ats.internal.arjuna.common.UidHelper;
import com.arjuna.ats.internal.jta.recovery.arjunacore.XARecoveryModule;
import com.arjuna.ats.jta.common.jtaPropertyManager;
import com.arjuna.ats.jta.recovery.XAResourceRecoveryHelper;
import com.arjuna.common.internal.util.propertyservice.BeanPopulator;
import jakarta.transaction.HeuristicMixedException;
import jakarta.transaction.HeuristicRollbackException;
import jakarta.transaction.RollbackException;
import jakarta.transaction.Transaction;
import jakarta.transaction.TransactionManager;

import javax.sql.XAConnection;
import javax.transaction.xa.XAException;
import javax.transaction.xa.XAResource;
import javax.transaction.xa.Xid;
import java.io.Serializable;
import java.sql.Connection;
import java.sql.SQLException;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * The same transfer as Transfer.java, but Narayana is the coordinator: it calls prepare and commit, and keeps its
 * decisions in its own log, a folder of files (the object store), in place of the table tpc_decisions.
 * <pre>
 * java -cp target/demo.jar demo.NarayanaTransfer &lt;from account&gt; &lt;to account&gt; &lt;amount&gt;
 * java -cp target/demo.jar demo.NarayanaTransfer --recover
 * </pre>
 * The log is in the folder NARAYANA_STORE, by default narayana-store in the current folder. Narayana marks its
 * transaction IDs with its own format ID and with the node name below: its recovery touches no other branch, and
 * transfer.py and Transfer.java leave its branches alone. --crash prepared, decided or half stops the program as in
 * transfer.py. Exit status: 0 done, 1 nothing transferred (or recovery not complete), 2 usage, 3 not finished.
 * <p>
 * In an application server all of this is configuration: the server starts Narayana, enlists the connections of an
 * XA data source by itself, and runs the recovery in the background.
 */
public final class NarayanaTransfer {

    /** Narayana's name for this program. Its recovery ends only the branches with this name in their ID. */
    private static final String NODE = "bank-demo";

    private static final String ATOMIC_ACTION = "/StateManager/BasicAction/TwoPhaseCoordinator/AtomicAction";

    private NarayanaTransfer() {
    }

    /** Before anything else of Narayana is used: it reads its settings once. */
    private static void configure() throws CoreEnvironmentBeanException {
        String store = System.getenv().getOrDefault("NARAYANA_STORE", "narayana-store");
        for (String name : new String[] {null, "communicationStore", "stateStore"}) {
            ObjectStoreEnvironmentBean bean = name == null
                    ? BeanPopulator.getDefaultInstance(ObjectStoreEnvironmentBean.class)
                    : BeanPopulator.getNamedInstance(ObjectStoreEnvironmentBean.class, name);
            bean.setObjectStoreDir(store);
        }
        arjPropertyManager.getCoreEnvironmentBean().setNodeIdentifier(NODE);
        jtaPropertyManager.getJTAEnvironmentBean().setXaRecoveryNodes(List.of(NODE));
        // A prepared branch of ours with nothing in the log is rolled back (presumed abort). Narayana waits a while
        // for the log of a transaction under way; here nothing else of this node runs at the same time.
        jtaPropertyManager.getJTAEnvironmentBean().setOrphanSafetyInterval(0);
        // the pause between the two passes of a recovery scan, in seconds
        recoveryPropertyManager.getRecoveryEnvironmentBean().setRecoveryBackoffPeriod(1);
    }

    /** --crash: the point at which the program stops. */
    private static String crash;
    private static final AtomicInteger prepared = new AtomicInteger(), committed = new AtomicInteger();

    private static void crashAt(String point) {
        if (!point.equals(crash)) return;
        System.out.println("crash: " + point);
        System.out.flush();
        Runtime.getRuntime().halt(1);           // no clean-up at all, as in a real crash
    }

    /** Connections that recovery made; closed at its end. */
    private static final List<XAConnection> opened = new ArrayList<>();

    /**
     * The branch of one bank, as Narayana sees it: every call goes on to the XAResource of Jaybird.
     * <p>
     * Narayana writes the resources of a transaction into its log. One that is Serializable is kept whole, and
     * recovery uses it as it is: this one then only knows its bank, and connects again. Otherwise the log keeps only
     * the Xid, and recovery has to find it in the list of recover(). Firebird keeps no row of a branch that was
     * committed in the usual way, so after a crash between two commits recovery would not find the one that went
     * through, and would wait for it for ever. With the resource kept whole, its commit gets XAER_NOTA, which Narayana
     * takes as "committed before".
     * <p>
     * The counts make the crash points independent of the order in which Narayana calls the banks.
     */
    private static final class BankResource implements XAResource, Serializable {
        private static final long serialVersionUID = 1L;
        private final String bank;
        private transient XAResource resource;

        BankResource(String bank, XAResource resource) {
            this.bank = bank;
            this.resource = resource;
        }

        private XAResource resource() throws XAException {
            if (resource == null) {                 // read back from the log
                try {
                    XAConnection connection = Banks.connect(bank);
                    synchronized (opened) {
                        opened.add(connection);
                    }
                    resource = connection.getXAResource();
                } catch (SQLException e) {
                    XAException x = new XAException(XAException.XAER_RMFAIL);   // "try again later"
                    x.initCause(e);
                    throw x;
                }
            }
            return resource;
        }

        @Override
        public int prepare(Xid xid) throws XAException {
            int vote = resource().prepare(xid);
            if (prepared.incrementAndGet() == 2) crashAt("prepared");          // before Narayana writes its log
            return vote;
        }

        @Override
        public void commit(Xid xid, boolean onePhase) throws XAException {
            crashAt("decided");                                     // the log is written, nothing is committed
            resource().commit(xid, onePhase);
            if (committed.incrementAndGet() == 1) crashAt("half");
        }

        @Override public void start(Xid xid, int flags) throws XAException { resource().start(xid, flags); }
        @Override public void end(Xid xid, int flags) throws XAException { resource().end(xid, flags); }
        @Override public void rollback(Xid xid) throws XAException { resource().rollback(xid); }
        @Override public void forget(Xid xid) throws XAException { resource().forget(xid); }
        @Override public Xid[] recover(int flag) throws XAException { return resource().recover(flag); }
        @Override public int getTransactionTimeout() throws XAException { return resource().getTransactionTimeout(); }
        @Override public boolean setTransactionTimeout(int s) throws XAException {
            return resource().setTransactionTimeout(s);
        }
        @Override public boolean isSameRM(XAResource other) throws XAException {
            return resource().isSameRM(other instanceof BankResource b ? b.resource() : other);
        }

        @Override
        public String toString() {
            return bank;
        }
    }

    /** Returns the exit status. */
    private static int transfer(int fromAccount, int toAccount, long amount) {
        TransactionManager tm = com.arjuna.ats.jta.TransactionManager.transactionManager();
        Map<String, XAConnection> banks = new LinkedHashMap<>();
        try {
            for (String name : List.of("bank_a", "bank_b")) banks.put(name, Banks.connect(name));
            tm.begin();
            try {
                Transaction transaction = tm.getTransaction();
                for (var bank : banks.entrySet()) {
                    // Narayana makes the Xid of each branch, and calls start() here and end() before prepare()
                    XAResource resource = bank.getValue().getXAResource();
                    transaction.enlistResource(new BankResource(bank.getKey(), resource));
                    boolean from = bank.getKey().equals("bank_a");
                    try (Connection connection = bank.getValue().getConnection()) {
                        Banks.addToBalance(connection, from ? fromAccount : toAccount, from ? -amount : amount);
                    }
                }
            } catch (Exception e) {
                tm.rollback();
                throw e;
            }
            tm.commit();                // both phases, and the log in between
            System.out.printf("transferred %d%n", amount);
            try (Connection a = banks.get("bank_a").getConnection(); Connection b = banks.get("bank_b").getConnection()) {
                System.out.printf("bank_a account %d: %d%n", fromAccount, Banks.balance(a, fromAccount));
                System.out.printf("bank_b account %d: %d%n", toAccount, Banks.balance(b, toAccount));
            }
            return 0;
        } catch (HeuristicMixedException | HeuristicRollbackException e) {
            System.err.println("not finished, run --recover: " + e);
            return 3;
        } catch (RollbackException e) {
            System.err.println("nothing transferred: " + message(e));
            return 1;
        } catch (Exception e) {
            System.err.println("nothing transferred: " + message(e));
            return 1;
        } finally {
            banks.values().forEach(Transfer::closeQuietly);
        }
    }

    /** For recovery: a connection to each bank, made when Narayana asks for it. */
    private static final class Helper implements XAResourceRecoveryHelper {
        private final List<XAConnection> connections = new ArrayList<>();

        @Override
        public boolean initialise(String p) {
            return true;
        }

        @Override
        public synchronized XAResource[] getXAResources() {
            close();
            List<XAResource> resources = new ArrayList<>();
            for (String name : List.of("bank_a", "bank_b")) {
                try {
                    XAConnection connection = Banks.connect(name);
                    connections.add(connection);
                    resources.add(connection.getXAResource());
                } catch (SQLException e) {
                    System.err.println("recovery not complete, " + name + ": " + message(e));
                }
            }
            return resources.toArray(new XAResource[0]);
        }

        synchronized void close() {
            connections.forEach(Transfer::closeQuietly);
            connections.clear();
        }
    }

    /** Transactions whose commit was decided and is not yet done everywhere. */
    private static int logged() throws Exception {
        InputObjectState uids = new InputObjectState();
        int count = 0;
        if (StoreManager.getRecoveryStore().allObjUids(ATOMIC_ACTION, uids)) {
            for (Uid uid = UidHelper.unpackFrom(uids); uid.notEquals(Uid.nullUid()); uid = UidHelper.unpackFrom(uids)) {
                count++;
            }
        }
        return count;
    }

    /** Returns the exit status. */
    private static int recover() throws Exception {
        RecoveryManager manager = RecoveryManager.manager(RecoveryManager.DIRECT_MANAGEMENT);
        Helper helper = new Helper();
        XARecoveryModule.getRegisteredXARecoveryModule().addXAResourceRecoveryHelper(helper);
        try {
            // A scan has two passes. The branches found in the first are ended in the second, and a transaction
            // in the log needs the branches that the XA module found before.
            for (int i = 0; i < 2; i++) manager.scan();
        } finally {
            manager.terminate();
            helper.close();
            opened.forEach(Transfer::closeQuietly);
        }
        int left = logged();
        System.out.println("left in the log: " + left);
        return left == 0 ? 0 : 1;
    }

    private static String message(Throwable e) {
        Throwable t = e.getCause() != null ? e.getCause() : e;
        return String.valueOf(t.getMessage()).replaceAll("\\s+", " ");
    }

    public static void main(String[] args) throws Exception {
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
        configure();
        System.exit(onlyRecover ? recover() : transfer(numbers.get(0), numbers.get(1), numbers.get(2)));
    }
}
