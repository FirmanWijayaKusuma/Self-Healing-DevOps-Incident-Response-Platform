package com.incidentplatform.core.outbox;

import java.util.Map;
import org.springframework.data.redis.connection.stream.RecordId;
import org.springframework.data.redis.connection.stream.StreamRecords;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.stereotype.Component;

/** Publishes with Redis XADD; the returned entry id is Redis's acknowledgement. */
@Component
class RedisStreamPublisher implements EventStreamPublisher {

    private final StringRedisTemplate redis;

    RedisStreamPublisher(StringRedisTemplate redis) {
        this.redis = redis;
    }

    @Override
    public String publish(String streamKey, Map<String, String> fields) {
        RecordId id = redis.opsForStream().add(StreamRecords.newRecord().in(streamKey).ofMap(fields));
        if (id == null) {
            throw new IllegalStateException("Redis returned no entry id for XADD to " + streamKey);
        }
        return id.getValue();
    }
}
