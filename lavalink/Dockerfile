# Lavalink server for Clarence. Deploy this folder as its own Railway service.
FROM ghcr.io/lavalink-devs/lavalink:4.2.2
COPY application.yml /opt/Lavalink/application.yml
# Railway bills for RAM the process actually holds, and the JVM grabs far more than its heap
# (metaspace, JIT code cache, thread stacks, direct buffers). These caps keep total usage ~350MB
# instead of 700MB+. SerialGC has the lowest overhead and its pauses are tiny on a 256MB heap.
# Raise -Xmx (e.g. via a Railway variable overriding _JAVA_OPTIONS) if you play in many servers at once.
ENV _JAVA_OPTIONS="-Xms64m -Xmx256m -XX:+UseSerialGC -XX:MaxMetaspaceSize=96m -XX:ReservedCodeCacheSize=48m -XX:MaxDirectMemorySize=64m -Xss512k -XX:+ExitOnOutOfMemoryError"
EXPOSE 2333
