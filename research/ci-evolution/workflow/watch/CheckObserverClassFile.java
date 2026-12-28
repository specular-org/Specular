import java.lang.classfile.ClassFile;
import java.lang.classfile.ClassTransform;
import java.lang.classfile.Opcode;
import java.lang.classfile.instruction.ReturnInstruction;
import java.lang.constant.ClassDesc;
import java.lang.constant.MethodTypeDesc;
import java.lang.instrument.ClassFileTransformer;
import java.lang.instrument.Instrumentation;
import java.security.ProtectionDomain;

/** JDK 24+ equivalent of CheckObserver. Only probe the state form of Tool.isValid. */
public final class CheckObserverClassFile {
    private static final String SIGNATURE = "(Ltlc2/tool/Action;Ltlc2/tool/TLCState;)Z";
    private static final MethodTypeDesc CALLBACK = MethodTypeDesc.ofDescriptor(
        "(ZLtlc2/tool/impl/Tool;Ltlc2/tool/Action;Ltlc2/tool/TLCState;)V");

    public static void premain(String arg, Instrumentation inst) {
        inst.addTransformer(new ClassFileTransformer() {
            @Override
            public byte[] transform(ClassLoader loader, String name, Class<?> cls, ProtectionDomain domain, byte[] bytes) {
                if (!"tlc2/tool/impl/Tool".equals(name)) return null;
                ClassFile cf = ClassFile.of();
                return cf.transformClass(cf.parse(bytes), ClassTransform.transformingMethodBodies(
                    method -> method.methodName().equalsString("isValid") && method.methodType().equalsString(SIGNATURE),
                    (code, element) -> {
                        if (element instanceof ReturnInstruction ret && ret.opcode() == Opcode.IRETURN) {
                            // Pass a copy to the observer, leaving TLC's return value on the stack.
                            code.dup().aload(0).aload(1).aload(2)
                                .invokestatic(ClassDesc.of("WatchEvents"), "returned", CALLBACK);
                        }
                        code.with(element);
                    }));
            }
        });
    }
}
