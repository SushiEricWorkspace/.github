/* 実行OSのcache索引を独立照合する。列挙全体を承認集合へ加えない。 */
#include <stdint.h>
#include <stdbool.h>
#include <stdio.h>
#include <uuid/uuid.h>
struct CacheText {
    uint64_t version, address, size;
    uuid_t uuid;
    const char *path;
    uint64_t offset;
};
extern bool _dyld_get_shared_cache_uuid(uuid_t);
extern int dyld_shared_cache_iterate_text(const uuid_t, void (^)(const struct CacheText *));
int main(void) {
    uuid_t cache;
    char text[37];
    if (!_dyld_get_shared_cache_uuid(cache)) return 1;
    uuid_unparse_lower(cache, text);
    printf("%s\n", text);
    __block int invalid = 0;
    int result = dyld_shared_cache_iterate_text(cache, ^(const struct CacheText *item) {
        if (!item || item->version < 1 || item->version > 2 || !item->path) { invalid = 1; return; }
        char id[37];
        uuid_unparse_lower(item->uuid, id);
        printf("%s\t%s\n", id, item->path);
    });
    return result || invalid ? 1 : 0;
}
