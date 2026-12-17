/* K01: identical integer stream, FIR, saturated PID, digest. No device I/O. */
#include <stdint.h>
static int clip(int x, int limit) {
    return x > limit ? limit : (x < -limit ? -limit : x);
}
int32_t bench_run(int seed, int n) {
    int a=0,b=0,prev=0,sum=0,h=0;
    for (int i=0;i<n;++i) {
        seed=(seed*109+89)%8192;
        int x=seed-4096;
        int e=(((i/128)%2)*2-1)*2048-(x+2*a+b);
        b=a; a=x;
        sum=clip(sum+e,32767);
        int y=clip(3*e+sum+2*(e-prev),30000);
        prev=e;
        h=(h*31+y+30000)%65521;
    }
    return h;
}
