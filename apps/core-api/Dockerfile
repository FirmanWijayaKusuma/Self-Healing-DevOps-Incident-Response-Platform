# Build stage: compile and package the Spring Boot jar. Tests are not run here (they need Docker for
# Testcontainers); run `mvn -B test` outside the image build.
FROM maven:3.9-eclipse-temurin-25 AS build
WORKDIR /build
# Dependencies first, so source-only changes reuse the cached dependency layer.
COPY pom.xml ./
RUN mvn -B -q dependency:go-offline
COPY src ./src
RUN mvn -B -q -DskipTests package \
    && cp target/core-api-*.jar app.jar \
    && java -Djarmode=tools -jar app.jar extract --layers --launcher --destination extracted

# Runtime stage: JRE only, non-root, one layer per Spring Boot jar layer.
FROM eclipse-temurin:25-jre
WORKDIR /app
# curl is only for the Compose healthcheck (GET /actuator/health); the base image does not ship it.
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 app && useradd --system --uid 10001 --gid app app
COPY --from=build /build/extracted/dependencies/ ./
COPY --from=build /build/extracted/spring-boot-loader/ ./
COPY --from=build /build/extracted/snapshot-dependencies/ ./
COPY --from=build /build/extracted/application/ ./
USER app
EXPOSE 8080
# Exec form: java is PID 1 and receives SIGTERM from `docker stop` (Spring Boot shuts down gracefully).
ENTRYPOINT ["java", "-XX:MaxRAMPercentage=75", "org.springframework.boot.loader.launch.JarLauncher"]
