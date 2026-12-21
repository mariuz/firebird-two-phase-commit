package demo;

import javax.transaction.xa.Xid;
import java.nio.charset.StandardCharsets;
import java.util.HexFormat;

/**
 * A transaction ID. JTA defines only the interface; a transaction manager brings its own class. Jaybird copies the
 * three values, so any implementation will do.
 */
record BankXid(int formatId, byte[] gtrid, byte[] bqual) implements Xid {

    static BankXid of(String gtrid, String bqual) {
        return new BankXid(Banks.FORMAT_ID, parse(gtrid), parse(bqual));
    }

    /** An ID given as hex:... stands for these bytes, everything else is text in UTF-8. */
    private static byte[] parse(String id) {
        return id.startsWith("hex:")
                ? HexFormat.of().parseHex(id.substring(4))
                : id.getBytes(StandardCharsets.UTF_8);
    }

    @Override
    public int getFormatId() {
        return formatId;
    }

    @Override
    public byte[] getGlobalTransactionId() {
        return gtrid.clone();
    }

    @Override
    public byte[] getBranchQualifier() {
        return bqual.clone();
    }
}
