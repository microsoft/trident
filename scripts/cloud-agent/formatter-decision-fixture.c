#include <errno.h>
#include <stddef.h>
#include <stdlib.h>
#include <string.h>
#include <selinux/selinux.h>

/* The installed 3.6 utility uses this public ABI, not the compiler host's policy. */
_Static_assert(sizeof(access_vector_t) == 4, "unsupported access-vector ABI");
_Static_assert(sizeof(security_class_t) == 2, "unsupported security-class ABI");
_Static_assert(sizeof(struct av_decision) == 24, "unsupported decision ABI");
_Static_assert(offsetof(struct av_decision, allowed) == 0, "allowed ABI");
_Static_assert(offsetof(struct av_decision, decided) == 4, "decided ABI");
_Static_assert(offsetof(struct av_decision, auditallow) == 8, "auditallow ABI");
_Static_assert(offsetof(struct av_decision, auditdeny) == 12, "auditdeny ABI");
_Static_assert(offsetof(struct av_decision, seqno) == 16, "seqno ABI");
_Static_assert(offsetof(struct av_decision, flags) == 20, "flags ABI");

static const char source_context[] = "system_u:system_r:trident_t:s0";
static const char target_context[] = "system_u:object_r:fsadm_exec_t:s0";

__attribute__((constructor))
static void fixture_class_directory(void)
{
    const char *root = getenv("TRIDENT_FORMATTER_FIXTURE_ROOT");
    if (!root || strncmp(root, "/var/tmp/trident-formatter.", 27) != 0)
        _Exit(125);
    /* Redirect only this fixture child's library lookup, never a kernel mount. */
    set_selinuxmnt(root);
}

int security_check_context(const char *context)
{
    if (!context || (strcmp(context, source_context) &&
                     strcmp(context, target_context))) {
        errno = EINVAL;
        return -1;
    }
    return 0;
}

int security_compute_av(const char *source, const char *target,
                        security_class_t class, access_vector_t requested,
                        struct av_decision *decision)
{
    const char *mode = getenv("TRIDENT_FORMATTER_FIXTURE_CASE");
    if (!mode || strcmp(source, source_context) ||
        strcmp(target, target_context) || class != 6 || requested != 1) {
        errno = EINVAL;
        return -1;
    }
    memset(decision, 0, sizeof(*decision));
    decision->decided = ~0U;
    decision->auditdeny = ~0U;
    if (!strcmp(mode, "allow")) {
        decision->allowed = 3;
    } else if (!strcmp(mode, "zero")) {
        decision->allowed = 0;
    } else if (!strcmp(mode, "auxiliary")) {
        decision->allowed = 3;
        decision->decided = 0;
        decision->auditallow = 1;
        decision->auditdeny = 0;
    } else if (!strcmp(mode, "unknown-bit")) {
        decision->allowed = 1U << 31;
    } else {
        errno = EIO;
        return -1;
    }
    return 0;
}
