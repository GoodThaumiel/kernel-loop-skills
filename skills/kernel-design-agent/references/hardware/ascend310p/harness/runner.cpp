// Reference single-stream ACL harness. Layout sizes are bytes per row except weights/workspace.
#include <acl/acl.h>
#include <algorithm>
#include <chrono>
#include <cstdint>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <stdexcept>
#include <string>
#include <vector>
using Byte = uint8_t;
using Clock = std::chrono::steady_clock;
extern "C" void launch(void*, Byte*, Byte*, Byte*, Byte*, Byte*, uint32_t, uint32_t, uint32_t);
static void check(aclError code, const char* op) {
    if (code == ACL_SUCCESS) return;
    const char* msg = aclGetRecentErrMsg();
    throw std::runtime_error(std::string(op)+" failed "+std::to_string(code)+(msg?msg:""));
}
#define ACL(expr) check((expr), #expr)
static size_t mul(size_t a,size_t b) {
    if (b && a>SIZE_MAX/b) throw std::overflow_error("buffer size");
    return a*b;
}
static Byte* alloc(size_t bytes,bool host=false) {
    void* p=nullptr;
    bytes=std::max<size_t>(32,bytes);
    if (host) ACL(aclrtMallocHost(&p,bytes));
    else ACL(aclrtMalloc(&p,bytes,ACL_MEM_MALLOC_NORMAL_ONLY));
    return static_cast<Byte*>(p);
}
static void load(const char* path, Byte* dst, size_t bytes) {
    std::ifstream f(path,std::ios::binary|std::ios::ate);
    if (!f || f.tellg()!=std::streamoff(bytes)) throw std::runtime_error(path);
    f.seekg(0);
    if (bytes && !f.read(reinterpret_cast<char*>(dst),bytes)) throw std::runtime_error(path);
}
static void append(const char* path,const Byte* src,size_t bytes) {
    std::ofstream f(path,std::ios::binary|std::ios::app);
    f.write(reinterpret_cast<const char*>(src),bytes);
    f.close();
    if (!f) throw std::runtime_error(path);
}
static void upload(Byte* dst,const Byte* src,size_t bytes) {
    if (bytes) ACL(aclrtMemcpy(dst,bytes,src,bytes,ACL_MEMCPY_HOST_TO_DEVICE));
}

int main(int argc,char** argv) try {
    if (argc!=17) throw std::runtime_error("use kda.py to invoke runner");
    std::string mode=argv[1];
    const bool verify=mode=="validate", probe=mode=="probe";
    if (!verify && !probe && mode!="bench") throw std::runtime_error("mode");
    auto num=[&](int i)->size_t {return std::stoull(argv[i]);};
    const int device=num(2);
    const size_t n=num(3),batch=num(4),blocks=num(5),steps=num(6);
    const size_t warm=num(7),windows=num(8),cut=num(9);
    const size_t xi=num(10),hi=num(11),wi=num(12),yi=num(13),ws=num(14);
    const bool returnState=num(15);
    if (!n||!batch||!blocks||!steps||!windows||!xi||!yi||(!probe&&cut))
        throw std::runtime_error("invalid parameters");
    const size_t X=mul(xi,n),H=mul(hi,n),Y=mul(yi,n);
    ACL(aclInit(nullptr));
    ACL(aclrtSetDevice(device));
    auto soc=aclrtGetSocName();
    if (!soc || std::string(soc)!=argv[16]) throw std::runtime_error("unexpected SoC");
    aclrtStream stream=nullptr;
    ACL(aclrtCreateStream(&stream));
    aclrtEvent start{},end{};
    if (probe) {
        ACL(aclrtCreateEventWithFlag(&start,ACL_EVENT_TIME_LINE));
        ACL(aclrtCreateEventWithFlag(&end,ACL_EVENT_TIME_LINE));
    }
    auto x=alloc(X),h=alloc(H),w=alloc(wi),y=alloc(Y),scratch=alloc(ws);
    auto hx=alloc(mul(X,steps),true),hh=alloc(H,true),hw=alloc(wi,true);
    auto hy=alloc(Y,true),hs=alloc(H,true);
    load("x.bin",hx,X*steps);
    load("state.bin",hh,H);
    load("weights.bin",hw,wi);
    upload(w,hw,wi);
    upload(h,hh,H);
    if (ws) ACL(aclrtMemset(scratch,ws,0,ws));
    struct Record {size_t window,offset,count; double ms; float event;};
    std::vector<Record> rows;
    rows.reserve(mul(windows,1+(n-1)/batch));
    for (size_t t=0;t<warm+windows;++t) {
        if (warm && t==warm) upload(h,hh,H);
        Byte* input=hx+X*(t<warm?t%steps:(t-warm)%steps);
        if (verify) ACL(aclrtMemset(y,Y,255,Y));
        auto origin=Clock::now();
        for (size_t i=0;i<n;i+=batch) {
            size_t m=std::min(batch,n-i);
            ACL(aclrtMemcpyAsync(x+i*xi,m*xi,input+i*xi,m*xi,ACL_MEMCPY_HOST_TO_DEVICE,stream));
            if (probe) ACL(aclrtRecordEvent(start,stream));
            launch(stream,x+i*xi,h+i*hi,w,y+i*yi,scratch,m,blocks,cut);
            if (probe) ACL(aclrtRecordEvent(end,stream));
            ACL(aclrtMemcpyAsync(hy+i*yi,m*yi,y+i*yi,m*yi,ACL_MEMCPY_DEVICE_TO_HOST,stream));
            if ((verify||returnState) && hi)
                ACL(aclrtMemcpyAsync(hs+i*hi,m*hi,h+i*hi,m*hi,ACL_MEMCPY_DEVICE_TO_HOST,stream));
            ACL(aclrtSynchronizeStream(stream));
            double elapsed=std::chrono::duration<double,std::milli>(Clock::now()-origin).count();
            float kernel=0;
            if (probe) {
                ACL(aclrtSynchronizeEvent(end));
                ACL(aclrtEventElapsedTime(&kernel,start,end));
            }
            if (t>=warm) rows.push_back({t-warm,i,m,elapsed,kernel});
        }
        if (verify) {
            append("y.bin",hy,Y);
            append("updated.bin",hs,H);
        }
    }
    std::ofstream file("timings.csv");
    file<<"window,offset,count,completion_ms,kernel_ms\n"<<std::setprecision(12);
    for (auto r: rows) {
        file<<r.window<<','<<r.offset<<','<<r.count<<','<<r.ms<<',';
        if (probe) file<<r.event;
        file<<'\n';
    }
    file.close();
    if (!file) throw std::runtime_error("timings.csv");
    if (probe) {ACL(aclrtDestroyEvent(start));ACL(aclrtDestroyEvent(end));}
    for (auto p: {x,h,w,y,scratch}) ACL(aclrtFree(p));
    for (auto p: {hx,hh,hw,hy,hs}) ACL(aclrtFreeHost(p));
    ACL(aclrtDestroyStream(stream));
    ACL(aclrtResetDevice(device));
    ACL(aclFinalize());
    return 0;
} catch(const std::exception& e) {
    std::cerr<<e.what()<<'\n';
    return 2;
}
