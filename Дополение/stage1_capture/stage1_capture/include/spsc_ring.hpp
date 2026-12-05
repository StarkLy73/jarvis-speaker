#pragma once
#include <array>
#include <atomic>
#include <cstdint>
#include <type_traits>

// Single-producer/single-consumer queue. Producer: ALSA capture thread.
// Consumer: file writer thread. Capacity is fixed and one slot is reserved.
template <typename T, std::size_t Capacity>
class SpscRing {
    static_assert(Capacity >= 2, "Capacity must be >= 2");
    static_assert(std::is_trivially_copyable<T>::value,
                  "Queue items must be trivially copyable");
public:
    bool push(const T& item) noexcept {
        const auto head = head_.load(std::memory_order_relaxed);
        const auto next = increment(head);
        if (next == tail_.load(std::memory_order_acquire)) return false;
        data_[head] = item;
        head_.store(next, std::memory_order_release);
        return true;
    }

    bool pop(T& item) noexcept {
        const auto tail = tail_.load(std::memory_order_relaxed);
        if (tail == head_.load(std::memory_order_acquire)) return false;
        item = data_[tail];
        tail_.store(increment(tail), std::memory_order_release);
        return true;
    }

private:
    static constexpr std::size_t increment(std::size_t i) noexcept {
        return (i + 1U) % Capacity;
    }

    alignas(64) std::array<T, Capacity> data_{};
    alignas(64) std::atomic<std::size_t> head_{0};
    alignas(64) std::atomic<std::size_t> tail_{0};
};
