# Boardfly 4×8×32

Минимальный стенд: иерархия TPU 8i (**4 × 8 × 32 = 1024** чипа) в [BookSim 2.0](https://github.com/booksim/booksim2).

![Иерархия Boardfly: K4 на плате, K8 в группе, группы через OCS](images/boardfly-hierarchy.png)

Слева — группа: 8 плат с полносвязными 4 TPU на каждой, платы тоже полносвязны. Справа — pod из групп через OCS.

Порты платы по [официальному deep dive](https://cloud.google.com/blog/products/compute/tpu-8t-and-tpu-8i-technical-deep-dive): **8 copper + 4 OCS**. Медь: K8 + diametric matching 8-го порта через центр группы — пары плат **(0,4)(1,5)(2,6)(3,7)**.

**Компромисс оптики.** Полный K32 даёт только 31 линк/группу при бюджете \(8 \times 4 = 32\), поэтому ровно 4 OCS на каждую плату из одного K32 не собрать. В модели: **K32 + perfect matching** из 16 параллельных OCS (второе ребро между парными группами на другом чипе). Итог: **ровно 4 OCS на плату, 1 на чип**, diam=7, N=1024. Trade-off — у 16 пар групп два оптических пути вместо одного.

```bash
sudo apt-get install -y build-essential flex bison python3
git submodule update --init --recursive
make
```

`scripts/boardfly.py` строит граф (K4 / K8+matching / K32+OCS-matching), проверяет порт-бюджет и диаметр, гоняет uniform-трафик.

Диаметр **7**: худший путь между чипами разных групп — три hops в группе-источнике, один оптический hop через OCS и три hops в группе назначения.

![Диаметр Boardfly: путь из 7 hops](images/boardfly-diameter.png)

Ожидаемый вывод:

```
n=1024 deg=5-7 mean=6.000 diam=7 asp=5.008 links=3072
ports copper=8-8 ocs=4-4 (mean 4.000) chip_ocs≤1
inj=0.02 latency=25.973 hops=5.982 accepted=0.020
```
