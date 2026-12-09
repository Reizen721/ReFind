#pragma once
#include <stdint.h>

enum class Decision { reject, acknowledgeOnly, apply };

// Unsigned subtraction gives consistent 32-bit uptime wraparound behavior.
inline Decision commandDecision(uint32_t now, uint32_t deadline, uint32_t seq,
                                uint32_t lastSeq, bool samePayload) {
  if ((deadline - now) > 2000u || seq == 0 || seq < lastSeq) return Decision::reject;
  if (seq == lastSeq) return samePayload ? Decision::acknowledgeOnly : Decision::reject;
  return Decision::apply;
}
