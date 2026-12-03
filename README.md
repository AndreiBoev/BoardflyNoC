# Boardfly 4×8×33

Минимальный стенд: иерархия TPU 8i (**4 × 8 × 33 = 1056** чипов) в [BookSim 2.0](https://github.com/booksim/booksim2). Число групп выбрано так, чтобы оптика совпала с бюджетом платы: K33 → 32 линка/группу = ровно **4 OCS на каждую плату** (и по одному на чип).

![Иерархия Boardfly: K4 на плате, K8 в группе, группы через OCS](images/boardfly-hierarchy.png)

Слева — группа: 8 плат с полносвязными 4 TPU на каждой, платы тоже полносвязны. Справа — pod из групп через OCS.

Порты платы по [официальному deep dive](https://cloud.google.com/blog/products/compute/tpu-8t-and-tpu-8i-technical-deep-dive): **8 copper + 4 OCS**. В графе: K8 + parallel matching → ровно 8 copper; K33 + укладка по индексу пира (`плата = idx%8`, `чип = idx//8`) → **ровно 4 OCS на плату, 1 на чип**.

```bash
sudo apt-get install -y build-essential flex bison python3
git submodule update --init --recursive
make
```

`scripts/boardfly.py` строит граф (K4 / K8+matching / K33), проверяет порт-бюджет и диаметр, гоняет uniform-трафик.

Диаметр **7**: худший путь между чипами разных групп — три hops в группе-источнике, один оптический hop через OCS и три hops в группе назначения.

![Диаметр Boardfly: путь из 7 hops](images/boardfly-diameter.png)

Ожидаемый вывод:

```
n=1056 deg=5-7 mean=6.000 diam=7 asp=4.998 links=3168
ports copper=8-8 ocs=4-4 (mean 4.000) chip_ocs≤1
inj=0.02 latency=25.990 hops=5.985 accepted=0.020
```
