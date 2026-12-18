import java.io.*;
import java.nio.*;
import java.util.*;
import org.apache.kafka.common.Uuid;
import org.apache.kafka.common.message.*;
import org.apache.kafka.common.protocol.*;
import org.apache.kafka.common.record.*;
import org.apache.kafka.common.requests.*;

import org.apache.kafka.common.security.scram.internals.*;
import org.apache.kafka.common.security.scram.ScramCredentialCallback;
import javax.security.auth.callback.NameCallback;

class Oracle {
    ScramSaslServer server;
    String name;
    Uuid id;
    MemoryRecords batch;
    int port;
    int creates, deletes, sent;
    static void check(boolean b) { if(!b) throw new AssertionError(); }
    ApiMessage handle(ApiMessage data) throws Exception {
        if (data instanceof SaslHandshakeRequestData h) {
            if (!h.mechanism().equals("PLAIN")) {
                var mechanism = ScramMechanism.forMechanismName(h.mechanism());
                var credential = new ScramFormatter(mechanism).generateCredential("synthetic", 4096);
                server = new ScramSaslServer(mechanism, Map.of(), callbacks -> {
                    for(var cb:callbacks) {
                        if(cb instanceof NameCallback name) check(name.getDefaultName().equals("test"));
                        if(cb instanceof ScramCredentialCallback c) c.scramCredential(credential);
                    }
                });
            }
            return new SaslHandshakeResponseData().setMechanisms(List.of(h.mechanism()));
        }
        if (data instanceof SaslAuthenticateRequestData s) {
            if(server!=null) return new SaslAuthenticateResponseData().setAuthBytes(server.evaluateResponse(s.authBytes()));
            check(Arrays.equals(s.authBytes(), "\0test\0synthetic".getBytes()));
            return new SaslAuthenticateResponseData();
        }
        if (data instanceof MetadataRequestData q) {
            check(q.topics()!=null && !q.allowAutoTopicCreation());
            var r=new MetadataResponseData().setControllerId(1).setClusterId("fixture-ID");
            for(int i=1;i<=3;i++) r.brokers().add(new MetadataResponseData.MetadataResponseBroker()
                .setNodeId(i).setHost("broker"+i+".trial.internal").setPort(port));
            for(var t:q.topics()){
                var row=new MetadataResponseData.MetadataResponseTopic().setName(t.name());
                if(name==null) row.setErrorCode((short)3);
                else {
                    check(t.name().equals(name));
                    row.setTopicId(id).setPartitions(List.of(new MetadataResponseData.MetadataResponsePartition().setLeaderId(2).setPartitionIndex(0)));
                }
                r.topics().add(row);
            }
            return r;
        }
        if (data instanceof CreateTopicsRequestData q) {
            check(!q.validateOnly() && name==null && q.topics().size()==1);
            var t=q.topics().iterator().next();
            check(t.numPartitions()==1 && t.replicationFactor()==-1 && t.configs().find("retention.ms").value().equals("600000"));
            name=t.name(); id=Uuid.randomUuid(); creates++;
            var r=new CreateTopicsResponseData();
            r.topics().add(new CreateTopicsResponseData.CreatableTopicResult().setName(name).setTopicId(id).setNumPartitions(1));
            return r;
        }
        if (data instanceof ProduceRequestData q) {
            check(q.acks()==-1 && q.transactionalId()==null);
            var topic=q.topicData().find(name);
            check(topic.partitionData().size()==1 && topic.partitionData().get(0).index()==0);
            batch=(MemoryRecords)topic.partitionData().get(0).records();
            int n=0;
            for (var b:batch.batches()){
                b.ensureValid();
                for(var rec:b){
                    check(rec.offset()==n);
                    byte[] v=new byte[rec.valueSize()];rec.value().get(v);
                    check(new String(v).matches("[a-f0-9]{48}:"+n)); n++;
                }
            }
            check(n==100);sent+=n;
            var r=new ProduceResponseData();
            r.responses().add(new ProduceResponseData.TopicProduceResponse().setName(name)
                .setPartitionResponses(List.of(new ProduceResponseData.PartitionProduceResponse().setIndex(0).setBaseOffset(0))));
            return r;
        }
        if (data instanceof FetchRequestData q) {
            check(q.topics().size()==1 && name.equals(q.topics().get(0).topic()) && q.topics().get(0).partitions().get(0).fetchOffset()==0);
            return new FetchResponseData().setResponses(List.of(new FetchResponseData.FetchableTopicResponse()
              .setTopic(name).setPartitions(List.of(new FetchResponseData.PartitionData().setPartitionIndex(0)
              .setHighWatermark(100).setLogStartOffset(0).setRecords(batch)))));
        }
        if (data instanceof DeleteTopicsRequestData q) {
            check(q.topics().size()==1 && q.topics().get(0).name()==null && q.topics().get(0).topicId().equals(id));
            var r=new DeleteTopicsResponseData();
            r.responses().add(new DeleteTopicsResponseData.DeletableTopicResult().setName(name).setTopicId(id));
            name=null; deletes++;
            return r;
        }
        throw new AssertionError();
    }
    public static void main(String[] args)throws Exception{
        Oracle oracle=new Oracle();
        DataInputStream in=new DataInputStream(System.in);
        DataOutputStream out=new DataOutputStream(System.out);
        while(true){
            try{oracle.port=in.readInt();}catch(EOFException e){break;}
            var buf=ByteBuffer.wrap(in.readNBytes(in.readInt()));
            var h=RequestHeader.parse(buf);
            var req=AbstractRequest.parseRequest(h.apiKey(),h.apiVersion(),buf).request;
            check(!buf.hasRemaining());
            var head=h.toResponseHeader();
            var header=MessageUtil.toByteBuffer(head.data(),head.headerVersion());
            var body=MessageUtil.toByteBuffer(oracle.handle(req.data()),h.apiVersion());
            out.writeInt(header.remaining()+body.remaining());
            out.write(header.array()); out.write(body.array()); out.flush();
            System.err.println(oracle.port+" "+h.apiKey()+" v"+h.apiVersion());
        }
        System.err.printf("Apache Kafka codec: created=%d checked=%d deleted=%d%n",oracle.creates,oracle.sent,oracle.deletes);
        check(oracle.creates==2 && oracle.sent==200 && oracle.deletes==2);
    }
}
